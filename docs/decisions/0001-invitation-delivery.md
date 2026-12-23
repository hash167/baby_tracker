# Invitation delivery and account recovery

## Decision

The first household admin is created by `manage.py bootstrap_household` from environment variables. Later accounts are created only from an admin-generated, single-use, expiring link. The link is shown once in the admin screen and shared by the admin. There is no transactional email provider in this version. The accept page shows the invited email. After the account is created, the app shows the assigned username. That person can sign in with the username or the invite email.

A forgotten password is recovered by an operator with Django admin or `manage.py changepassword`. **Change password** requires the current password on a signed-in session, and a new invite is refused when that email already has an account. An in-app admin password reset is deferred to a follow-up. Password storage and sessions use Django's auth framework. The invite token is a `django.core.signing` value and is not stored on the invitation row.

## Why

The product requirement is invite-only accounts, and no mail provider is assumed to be configured. The issue names admin-shared one-time links as the fallback until a provider is chosen. This decision is that fallback, adopted so the app can run without an external mail account.

## Later

A mail provider can send the same link and a password-reset link. That change should keep the single-use expiry checks and should still avoid logging the token.
