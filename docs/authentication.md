# Authentication, onboarding, and recovery

The app uses Django usernames and passwords with database-backed sessions, optional Google sign-in through `django-allauth`, and optional WebAuthn passkeys through Duo Labs `webauthn` (py_webauthn) 3.0.1. Authentication is required by default for every view; only sign-in, the passkey second-factor step, first-run setup, invitation acceptance, account recovery, the privacy and data policy page, (when Google is configured) the Google OAuth start and callback paths, and (in production mode) the one-time break-glass link are public. Financial records must be queried through the model `visible_to()` methods so private records do not appear in pages, aggregates, searches, errors, or exports.

## First member

Set `DJANGO_SECRET_KEY` to a long random value and apply migrations. While no `User` or `Person` exists, open `/setup/` in the browser. That page requires `SETUP_CODE` from the environment (compared in constant time, never logged or shown again). Submit the code, a username, display name, household name, and a password twice. Django's password validators apply, and surrounding whitespace is stripped the same way as on the other password forms. The page also shows the current privacy and data policy; accepting it is optional at setup. Success creates the household, starter categories, and eight one-time recovery codes, then signs the member in. After the first member exists, `/setup/` returns 404. Sign-in redirects to setup while no member exists. When Google sign-in is configured, the same page offers **Set up with Google**. The setup code is checked before the browser is redirected to Google.

If `SETUP_CODE` is unset, the page tells the operator to set it and does not create a user. Failed setup-code attempts use the same login throttle as sign-in. Concurrent submissions are serialized with a database lock so only one first member can be created.

The management command remains available and does not require `SETUP_CODE`:

```console
python manage.py seed_first_user --username USERNAME --display-name "DISPLAY NAME" --household "HOUSEHOLD NAME"
```

The command works only while no `Person` exists. It prompts twice for a password and applies Django's configured password validators. It then prints eight one-time recovery codes. Store those codes in a password manager; the app stores only keyed digests and cannot display them again.

## Inviting another member

Any person with a current household membership can open **Invite a household member** and create a code. The raw code is shown only in that response. Share it outside the app using a trusted channel. The recipient enters it on **Use an invitation**, chooses a username and either a password or **Join with Google**, sees the current privacy and data policy, and receives their own eight recovery codes. Accepting the policy is optional; without it the member can use the app but cannot use an AI backend.

An invitation can be used once and expires after 48 hours. Creating a new invitation does not invalidate older unused invitations. Unused invitations stop working when the member who created them leaves the household, is removed by the operator, or deletes their data. `INVITATION_TTL_HOURS` can change the duration for future codes.

## Google sign-in

Google sign-in is off unless both `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are set. With those unset, sign-in, join, and setup look and behave as password-only. When they are set, **Sign in with Google** is shown first on the sign-in page; password sign-in remains. Identities are matched by Google's subject id (`sub`), and only when Google reports a verified email. An email address match alone never signs anyone in or links accounts.

A Google identity that is not already linked is refused at sign-in and does not create an account. New members still need a valid invitation (or first-run setup). A signed-in member can connect or disconnect Google and add or remove a password on **Account**, but cannot remove their last remaining method. Recovery codes still work for Google-only members; recovery sets a password.

The OAuth handshake uses `state` and PKCE. The app does not store Google access or refresh tokens. Absolute session expiry is set at sign-in for both methods. Failed Google sign-in attempts for the same client address use the login throttle (see Sessions and sign-in protection). Standalone home-screen mode (issue #103) uses the same redirect; confirm password and Google sign-in on a real iPhone after install. There is no service worker.

**Owner step before enabling public access:** in the Google Cloud Console OAuth client, add `https://<public-host>/accounts/google/login/callback/` under **Authorized redirect URIs**. Keep the tailnet callback URI there as well, and add both matching HTTPS origins under **Authorized JavaScript origins**. Include a non-default port in the matching origin and callback URI. The redirect path and trailing slash must match exactly.

## Production mode: Google-only sign-in

`GOOGLE_ONLY_SIGN_IN=true` turns on production mode (#792, owner decision 2026-11-24 on #750). It is off by default, so development, tests and a deployment that has not set it behave as described in the rest of this page. The accepted values are `true` and `false` in any letter case; left unset or empty it is off. The app refuses to start with any other value, so a typo cannot leave passwords on unnoticed, and refuses to start with it on unless `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are both set.

In production mode Google is the only way in, from the public address, the tailnet and loopback alike:

- The sign-in page offers only **Sign in with Google**. A POST of a username and password to `/sign-in/` answers 403, checks no password, counts nothing toward a throttle and creates no session.
- Join and first-run setup offer only **Join with Google** and **Set up with Google**. A password submission to either answers 403 and creates no member. The invitation and `SETUP_CODE` rules are unchanged.
- A password never confirms a sensitive action. A member confirms with Google or a passkey.
- `/recover/` and the passkey step after a password (`/sign-in/passkey/…`) return 404. Recovery only sets a password, which signs nobody in here. New members still receive recovery codes; they work again only if production mode is turned off.
- **Sign-in & security** offers no **Add password**, and Google cannot be disconnected, because it is the member's last sign-in method even when an old password is still stored. **Remove password** stays.
- `seed_first_user` still creates a first member with a password, who cannot sign in with it in production mode. Use `/setup/` with Google instead, or follow the seed with the break-glass command below and connect Google.

Before turning production mode on, every member must have connected Google on **Sign-in & security**. A member who has not gets back in only through break-glass.

### Break-glass

A member who cannot sign in (a lost or compromised Google account, Google sign-in being unavailable, or with passwords on a lost password and no recovery code) regains access through a management command run on the host. The command works with production mode on or off (owner decision 2026-11-25 on #792). In production mode there is no password form and no other fallback.

```console
python manage.py break_glass_sign_in --username USERNAME
python manage.py break_glass_sign_in --username USERNAME --unlink-google
```

The command prints a one-time path, `/break-glass/<token>/`. Add it to the app's tailnet address, `https://<tailnet-host>/break-glass/<token>/`, open it, and press **Sign in**. That signs the member in with a normal session, counts as a fresh confirmation, and lands on **Sign-in & security**.

- With `--unlink-google` the command also removes the member's Google link (recorded as a Google disconnect in the audit trail), so the member can **Connect Google** with another Google account after signing in. Connect it within ten minutes of signing in: after that the app asks for a fresh confirmation, which a member with no Google link and no passkey cannot give, and a new link is needed. Without it the link is left alone, which is right when Google was only unavailable.
- Issuing a link signs the member out everywhere: every existing session ends and any unfinished sign-in is dropped, in the same transaction that creates the link and removes the Google link. Using the link does the same again before it starts the new session, so that session is the member's only one. Other members are not affected.
- The link expires after 15 minutes and works once. Opening it changes nothing until **Sign in** is pressed. Issuing a new link for the same member cancels the earlier one.
- The database holds only a keyed digest of the token. Treat the printed path as a secret until it is used.
- The link is refused for any request that carries `CF-Connecting-IP`. Cloudflare adds that header to every request it forwards and a visitor cannot remove it, so the link works over the tailnet or loopback, never through the public tunnel. Every refusal (unknown, expired, used or public) is the same 404, and wrong tokens count toward the per-address throttle.
- The command works only for an existing member. It does not set or change a password. It is recorded in the operator journal, and the member's security events show **Break-glass sign-in link issued on the host** and **Signed in with a break-glass link**.

## Passkeys

Passkeys are optional. On **Settings → Sign-in & security**, a member can register Face ID, Touch ID, Windows Hello, or a security key, name it, and later remove it. Adding, removing, and turning the requirement on or off are sensitive actions and need a fresh confirmation. A passkey assertion also counts as that confirmation. The relying party ID is the MagicDNS hostname from `DJANGO_ALLOWED_HOSTS` (no port). The browser origin must be listed in `DJANGO_CSRF_TRUSTED_ORIGINS`, including a non-default Serve port such as `:10443`.

WebAuthn in browsers requires a secure context. Register and assert passkeys over the tailnet HTTPS name from `tailscale serve`, not over plain HTTP or a raw IP. `localhost` is allowed only for local development.

When at least one passkey is registered, the member can turn on **Require a passkey after password**. Password sign-in then stores a pending login and asks for a passkey before a session is created. The pending login expires after `PASSKEY_PENDING_MAX_AGE_SECONDS` seconds (300 by default); after that the member signs in with the password again. An unused recovery code can finish that step instead and is then used up. Removing the last passkey turns the requirement off. Google sign-in is not asked for a passkey.

django-allauth's MFA extra is not used: this app's password sign-in and re-auth views are custom, and TOTP is out of scope.

## Recovery

On **Recover account**, a person enters their username, one unused recovery code, and a new password. A successful recovery consumes the code and deletes every existing server-side session for that user. Other recovery codes remain valid. There is deliberately no email, administrator, or host CLI password-reset path. If the only member loses both the password and every recovery code, the account cannot be recovered through the application; restore a database backup or rebuild the installation. In production mode this page is off and the host break-glass command above takes its place.

## Sessions and sign-in protection

Sessions expire 28 days after sign-in and do not extend with activity. Signing out deletes the current server-side session. A request without a session goes to sign-in with its path as `next`, and signing in returns there with a GET. So that a form submitted after the session ended never lands on a 405 page, every action a signed-in member takes by POST only (`finance.post_only.post_only` in place of `require_POST`, #705) answers a GET by redirecting to a page on this site: a safe `?next=` when the URL carries one, otherwise the page the action's form lives on or returns to. That GET never runs the action, never looks up the object named in the path, and changes nothing; the member submits again. CSRF and permission checks on the POST are unchanged, and other methods still get 405. Five failed attempts for the same normalized username and client address within 15 minutes block that pair for 15 minutes. Separately, 20 failed attempts for one username within 15 minutes, from any mix of addresses, block that username until the 15-minute window ends; the block ends with its window so failures sent on purpose can lock a member out for at most 15 minutes at a time. A successful sign-in or confirmation clears only its own username-and-address count; the username count runs to the end of its window, since one client's success says nothing about failures other clients sent. Sign-ins, confirmations, recoveries and passkey steps for one username that arrive together are checked one after another, each kind against its own limit, and a correct one never counts as a failure. Attempts with the setup code are checked in the same way, and so are those with a one-time sign-in link, which count by client address only. An attempt during a block is not compared and does not change the block. Password sign-in, the passkey step's recovery code and passkey assertions count toward both limits, and the setup code counts toward both under one shared name. The confirmation step and account recovery count on limits of their own (see **Confirmation and sign-in rules** below). Google sign-in failures for a client address use the pair limiter only, since no guessable secret is tied to a name; a failed Google callback counts only when it belongs to a Google sign-in this browser session started. The client address comes from a proxy header only when the connection comes from an address in `TRUSTED_PROXY_IPS` (Tailscale Serve, the cloudflared connector): `CF-Connecting-IP` when the request carries it, otherwise the right-most `X-Forwarded-For` hop. The header that is present decides, and a value that is not an IP address falls back to the connecting address. From any other address both headers are ignored and the connecting address is used. Every address in `TRUSTED_PROXY_IPS` is trusted for both headers, so each proxy listed there must either set `CF-Connecting-IP` itself or be one whose clients gain nothing by sending it: Tailscale Serve passes a client-sent `CF-Connecting-IP` through, so a tailnet device can choose the address recorded for it, and the per-username limit still bounds what that buys. Responses remain generic so they do not confirm whether a username exists.

The defaults can be changed with `DJANGO_SESSION_COOKIE_AGE`, `LOGIN_FAILURE_LIMIT`, `LOGIN_FAILURE_WINDOW_SECONDS`, `LOGIN_BLOCK_SECONDS`, `LOGIN_USERNAME_FAILURE_LIMIT`, and `LOGIN_USERNAME_FAILURE_WINDOW_SECONDS`. Set any of these, and `INVITATION_TTL_HOURS`, `REAUTH_WINDOW_SECONDS`, `GOOGLE_REAUTH_MAX_AGE_SECONDS`, `PASSKEY_PENDING_MAX_AGE_SECONDS` and the confirmation and recovery limits named under **Confirmation and sign-in rules**, in the env file that `docker compose --env-file` reads (see [deployment](deployment.md)), then recreate the `app` container. `compose.yml` passes each one to the `app` service, and `.env.example` lists each with its default. The six failure windows (`LOGIN_FAILURE_WINDOW_SECONDS`, `LOGIN_USERNAME_FAILURE_WINDOW_SECONDS` and the `REAUTH_` and `RECOVERY_` settings with the same endings) also go to the `background` service, whose daily clean-up uses the same windows as the app. After changing one of them, recreate both the `app` and `background` containers. The smallest value for each of these limits and durations is 1: a lower one stops start-up with a message that names the setting. `TRUSTED_PROXY_IPS` is a comma-separated list of addresses and CIDRs; the literal `default-gateway` stands for the container's default gateway, and an invalid entry stops start-up. It is empty (trust no proxy) unless set. Values are seconds except the invitation duration noted above.

Sensitive actions (invite, leave household, change sign-in methods, add or remove a passkey, share or unshare an account, change co-owned or lent, archive or delete an account, download a data export or a year-end CSV, connect or disconnect SimpleFIN, and connect, change, or disconnect an AI backend) require a fresh confirmation. One confirmation covers further sensitive actions for ten minutes in the same session (`REAUTH_WINDOW_SECONDS`). The timestamp lives in the server-side session, is set at sign-in and after a successful confirmation, and is cleared on sign-out. A sensitive POST without a fresh confirmation is not performed; the member is sent to `/reauth/` and then back to the form to submit again. Failed confirmations count on the confirmation's own limits (see **Confirmation and sign-in rules** below). Recovery codes are not accepted for this confirmation. `GOOGLE_REAUTH_MAX_AGE_SECONDS` bounds how recent a Google ID token `auth_time` must be. The confirmation request uses `prompt=select_account` with `max_age=0` and asks for `auth_time` through the `claims` parameter. Google sends `auth_time` only to published, verified apps; without it, the ID token must have been issued (`iat`) within the same bound. That proves a fresh round trip through the account chooser for the member's own Google account, not a fresh Google password entry. Signing in again with Google from an already signed-in session never counts as confirmation.

### Sign-in changes end other sessions

When a member changes how they sign in on **Sign-in & security**, the app signs out every other session of theirs and keeps the one they made the change from. That covers setting, changing or removing the password, disconnecting Google, removing a passkey, and turning on **Require a passkey after password**. It works like **Sign out everywhere else**: the other sessions end, leave the session list, and any unfinished passkey sign-in is dropped. When at least one other session was signed out, the page then says so. The change and the sign-out succeed or fail together. Connecting Google, adding a passkey and turning the requirement off do not sign out other sessions, and neither does a change that is refused. Break-glass is unchanged: issuing and using a link already ends all of the member's sessions.

The **Signed out** event for sessions ended this way, or from the session list, and the **Passkey removed**, **Google account connected**, **Passkey after password turned on** and **Passkey after password turned off** events record the address and device of the browser that made the change. Removing the last passkey while it is required after the password turns the requirement off, so it lists both **Passkey removed** and **Passkey after password turned off**. A change that is refused, or that changes nothing, lists none of these. Events from host commands, which have no browser, leave both empty.

### Confirmation and sign-in rules

- **A member who requires a passkey confirms with a passkey.** When **Require a passkey after password** is on, `/reauth/` does not offer the password, and a password posted anyway gets the generic failure without being checked or counted. The member confirms with a passkey, or with Google when it is linked. A member without the requirement still confirms with a password. In production mode a password never confirms, as before.
- **A confirmation records how it was earned.** The session keeps the method next to the time: password, passkey, Google, recovery code, break-glass, or setup. While **Require a passkey after password** is on, only a passkey, Google or break-glass confirmation counts, and that is checked when the action is taken. So a sign-in finished at the passkey step with a recovery code signs the member in but does not count as a confirmation, and neither does a password confirmation from before the requirement was turned on. Those members confirm again with a passkey or Google before any sensitive action, including removing the last passkey (which turns the requirement off), turning the requirement off, adding a passkey, setting a password and linking Google. A member who has lost their only passkey and has no Google uses the host break-glass command (above): its sign-in counts as a confirmation and lands on **Sign-in & security**, where the passkey can be removed.
- **Archive asks for a confirmation.** Archiving an account is a sensitive action like sharing, making private and deleting. Who may archive is unchanged.
- **Year-end CSVs ask for a confirmation.** Each year-end CSV downloads through a form on the report's **Export** menu: a POST with a CSRF token, like the transactions CSV and the data export. It needs a fresh confirmation. Without one the member goes to `/reauth/` and back to the year-end report with the same year and scope, and chooses the download again. A download records a **Data exported** security event with the member, time, address and device. Opening a year-end CSV address with a GET returns to the year-end report, downloads nothing and records nothing.
- **The confirmation and recovery have their own limits.** Failed confirmations (password at `/reauth/`, passkey assertions for a confirmation) and failed recovery codes on **Recover account** count on their own counters: per username and client address, and per username across addresses. Failed password sign-ins from any address do not block a member's confirmation or recovery codes, and the reverse holds too. The limits default to the sign-in ones and are set with `REAUTH_FAILURE_LIMIT`, `REAUTH_FAILURE_WINDOW_SECONDS`, `REAUTH_BLOCK_SECONDS`, `REAUTH_USERNAME_FAILURE_LIMIT` and `REAUTH_USERNAME_FAILURE_WINDOW_SECONDS` for the confirmation, and `RECOVERY_FAILURE_LIMIT`, `RECOVERY_FAILURE_WINDOW_SECONDS`, `RECOVERY_BLOCK_SECONDS`, `RECOVERY_USERNAME_FAILURE_LIMIT` and `RECOVERY_USERNAME_FAILURE_WINDOW_SECONDS` for recovery. Each one left unset or empty uses the matching `LOGIN_` value, including one you changed. The smallest value for each is 1, and a lower one stops start-up. Set them in the same env file as the sign-in limits. After changing a failure window, recreate both the `app` and `background` containers. The passkey step after a password is part of sign-in and stays on the sign-in limits. Google confirmation keeps its per-address limit. Responses stay generic.

Superseded (owner decisions 2026-12-15 and 2026-12-21):
- "Password sign-in, re-authentication, recovery codes, the passkey step's recovery code and passkey assertions all count toward both limits": re-authentication, passkey assertions for a confirmation and recovery codes on **Recover account** now have their own limits.
- "Failed confirmations use the login throttle.": they use the confirmation's own limits.
- The passkey requirement covering sign-in only: it now covers the confirmation too.
- "The timestamp ... is set at sign-in and after a successful confirmation": it is still set then, but for a member who requires a passkey, only a passkey, Google or break-glass one counts.
- The year-end CSVs as links (GET downloads): they are form POSTs now.

### Sign-in changes end other sessions

When a member changes how they sign in on **Sign-in & security**, the app signs out every other session of theirs and keeps the one they made the change from. That covers setting, changing or removing the password, disconnecting Google, removing a passkey, and turning on **Require a passkey after password**. It works like **Sign out everywhere else**: the other sessions end, leave the session list, and any unfinished passkey sign-in is dropped. When at least one other session was signed out, the page then says so. The change and the sign-out succeed or fail together. Connecting Google, adding a passkey and turning the requirement off do not sign out other sessions, and neither does a change that is refused. Break-glass is unchanged: issuing and using a link already ends all of the member's sessions.

The **Signed out** event for sessions ended this way, or from the session list, and the **Passkey removed**, **Google account connected**, **Passkey after password turned on** and **Passkey after password turned off** events record the address and device of the browser that made the change. Removing the last passkey while it is required after the password turns the requirement off, so it lists both **Passkey removed** and **Passkey after password turned off**. A change that is refused, or that changes nothing, lists none of these. Events from host commands, which have no browser, leave both empty.

## HTTPS settings

The deployment must terminate HTTPS at its proxy and forward `X-Forwarded-Proto: https`. Use `tailscale serve` for the tailnet hostname and the configured public tunnel for the public hostname. Direct HTTP requests redirect to HTTPS. Configure these environment variables:

- `DJANGO_SECRET_KEY`: required; use a long random value and keep it out of Git and logs.
- `DJANGO_ALLOWED_HOSTS`: comma-separated tailnet and public hostnames accepted by Django. Keep the tailnet hostname first; the first concrete host also supplies the passkey relying-party ID.
- `DJANGO_CSRF_TRUSTED_ORIGINS`: comma-separated HTTPS origins for both hostnames, including the scheme.

For the public hostname beside the tailnet name, replace both placeholders and keep the same order:

```dotenv
DJANGO_ALLOWED_HOSTS=<tailnet-host>,<public-host>
DJANGO_CSRF_TRUSTED_ORIGINS=https://<tailnet-host>,https://<public-host>
```

Secure session and CSRF cookies, HTTPS redirects, and one-year HSTS are enabled by default. `DJANGO_SECURE_COOKIES`, `DJANGO_SECURE_SSL_REDIRECT`, and `DJANGO_SECURE_HSTS_SECONDS` exist for isolated local development and tests; do not weaken them on the deployed app.

Every response carries a strict `Content-Security-Policy` and a `Permissions-Policy` (camera, microphone, geolocation, payment and USB off). The policy allows scripts, styles, fonts and requests from the app's own origin only, blocks inline `<script>` and `on*=` handlers, and lets forms post to the app and to `https://accounts.google.com` (the Google sign-in form posts to the app, which redirects there). Keep all page JavaScript in `static/js/`; use `data-confirm="..."` on a form and `data-open-dialog="<id>"` on a button instead of inline handlers. The `CONTENT_SECURITY_POLICY` and `PERMISSIONS_POLICY` environment variables replace either header; an empty value sends none. Compose does not pass them by default, so add them to the app service's environment if you need to loosen a policy.

## Privacy and data policy

`/privacy-policy/` is public. It shows the current version number, published date, and stored text. First-run setup, invitation join, and Google sign-up present the same text and an optional acceptance checkbox. Existing members who are not in acceptance see a persistent prompt until they accept or dismiss it. A member who is not in acceptance can use the app but cannot use an AI backend. Household-shared data may reach a member's AI backend only while every current member is in acceptance (`may_use_ai` / `household_ai_allowed`). Account settings shows that state and records a new acceptance of the current version.

Operators replace the default text with `PRIVACY_POLICY_PATH` (a file, or a directory containing `privacy-policy.md`) and publish with `python manage.py publish_privacy_policy` (add `--material` when members must accept again). The first published version is always material. Acceptance rows are included in that member's data export.

