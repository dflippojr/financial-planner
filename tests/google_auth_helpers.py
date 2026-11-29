"""Aggregate sign-in assertions over the production availability checks."""

from finance.google_auth import has_usable_google_sign_in, has_usable_password_sign_in


def sign_in_method_count(user):
    count = 0
    if has_usable_password_sign_in(user):
        count += 1
    if has_usable_google_sign_in(user):
        count += 1
    return count
