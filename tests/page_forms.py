"""Open a page, change some fields of one of its forms and send it, as a browser without JavaScript does."""

from html.parser import HTMLParser


class _Forms(HTMLParser):
    """Every form of a page: its action, and (name, value) for each field a browser would send."""

    def __init__(self):
        super().__init__()
        self.forms = []
        self._form = self._select = self._text = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self._form = {"action": attrs.get("action", ""), "method": (attrs.get("method") or "get").lower(),
                          "autocomplete": attrs.get("autocomplete", ""), "fields": [], "names": set()}
            self.forms.append(self._form)
        name = attrs.get("name")
        if self._form is None or (tag != "option" and not name):
            return
        if name:
            self._form["names"].add(name)
        if tag == "input":
            kind = attrs.get("type", "text")
            if kind in ("checkbox", "radio"):
                if "checked" in attrs:
                    self._form["fields"].append((name, attrs.get("value", "on")))
            elif kind not in ("submit", "button", "file"):
                self._form["fields"].append((name, attrs.get("value") or ""))
        elif tag == "select":
            self._select = {"name": name, "first": None, "chosen": None}
        elif tag == "option" and self._select is not None:
            value = attrs.get("value", "")
            if self._select["first"] is None:
                self._select["first"] = value
            if "selected" in attrs:
                self._select["chosen"] = value
        elif tag == "textarea":
            self._text = [name, ""]

    def handle_data(self, data):
        if self._text is not None:
            self._text[1] += data

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "select" and self._select is not None:
            chosen = self._select["chosen"] if self._select["chosen"] is not None else self._select["first"]
            if self._form is not None and chosen is not None:
                self._form["fields"].append((self._select["name"], chosen))
            self._select = None
        elif tag == "textarea" and self._text is not None:
            if self._form is not None:
                self._form["fields"].append((self._text[0], self._text[1].removeprefix("\n")))
            self._text = None


class OpenForm:
    """One form of a page as it was when the page was opened."""

    def __init__(self, client, url, html, has):
        parser = _Forms()
        parser.feed(html)
        found = [form for form in parser.forms if form["method"] == "post" and has in form["names"]]
        assert len(found) == 1, f"{len(found)} forms with {has!r} on {url}"
        self.client, self.html, self.has = client, html, has
        self.url = found[0]["action"] or url
        self.fields = found[0]["fields"]
        self.names = found[0]["names"]
        self.autocomplete = found[0]["autocomplete"]

    def value(self, name):
        """The value the form would send for one field; a list for a field it sends more than once."""
        values = [value for key, value in self.fields if key == name]
        return values if len(values) > 1 else (values[0] if values else None)

    def send(self, **changes):
        """Send the form with some fields changed; None leaves a field out, a list sends it several times."""
        data = {}
        for name, value in self.fields:
            if name not in changes:
                data.setdefault(name, []).append(value)
        for name, value in changes.items():
            if value is not None:
                data[name] = value if isinstance(value, list) else [value]
        # Browsers send every line break as CR LF.
        data = {name: [str(value).replace("\r\n", "\n").replace("\n", "\r\n") for value in values]
                for name, values in data.items()}
        return self.client.post(self.url, data)

    def again(self, response):
        """The same form on the page that came back."""
        return OpenForm(self.client, self.url, response.content.decode(), self.has)


def open_form(client, url, has):
    """The POST form on the page at `url` that has a field named `has`."""
    response = client.get(url)
    assert response.status_code == 200, (url, response.status_code)
    return OpenForm(client, url, response.content.decode(), has)
