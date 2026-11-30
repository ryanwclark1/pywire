"""Authentication-policy bindings for pywire.

A user defines authentication for a pywire server by subclassing
`AuthSource` and implementing the async `get_password` callback:

```python
from pywire.auth import AuthSource, LoginInfo, Password

class StaticUsers(AuthSource):
    def __init__(self, users: dict[str, bytes]) -> None:
        self.users = users

    async def get_password(self, login: LoginInfo) -> Password:
        user = login.user or ""
        try:
            return Password(self.users[user])
        except KeyError:
            from pywire.errors import InvalidPassword
            raise InvalidPassword(user) from None
```

The cleartext and SCRAM startup handlers live in `pywire.server`; they consume an
`AuthSource` instance per connection.

`LoginInfo` and `Password` are pyclass-shaped and immutable. They form
the contract between the Rust side (pgwire's startup handler) and the
Python side (your auth policy).
"""

from __future__ import annotations

import abc
from dataclasses import dataclass

from pywire._pywire.auth import LoginInfo, Password, ScramVerifier


class AuthSource(abc.ABC):
    """Abstract async source of password material.

    Subclass and implement `get_password` to teach a pywire server how
    to look up credentials for the connecting user. The method is
    awaited inside pywire's tokio runtime; long-running lookups (DB
    fetches, LDAP, HTTP) are fine — they will not block the runtime so
    long as they themselves are async.
    """

    @abc.abstractmethod
    async def get_password(self, login: LoginInfo) -> Password:
        """Return the password material for `login`.

        Raise `pywire.errors.InvalidPassword` (or any subclass of
        `pywire.errors.AuthError`) to reject the connection. Any other
        exception is surfaced to the client as a server-side error.
        """


class ScramVerifierSource(abc.ABC):
    """Abstract async source of stored SCRAM-SHA-256 verifiers.

    Use with ``serve(..., auth_method="scram-sha-256-verifier")``. pywire
    checks the client's proof against the verifier the way PostgreSQL checks
    ``pg_authid.rolpassword``, so the server never needs the password or the
    salted password.
    """

    @abc.abstractmethod
    async def get_scram_verifier(self, login: LoginInfo) -> ScramVerifier | None:
        """Return the verifier for `login`, or ``None`` if there is none.

        Return ``None`` for an unknown user or a user without a SCRAM
        verifier: pywire then runs the exchange against a mock verifier and
        fails it exactly like a wrong password, so clients cannot probe which
        users exist. ``ScramVerifier.parse`` reads PostgreSQL's
        ``SCRAM-SHA-256$<iterations>:<salt>$<StoredKey>:<ServerKey>`` text.
        """


@dataclass(frozen=True)
class OAuthValidation:
    """Result of checking a bearer token for the requested database user."""

    authorized: bool
    authn_id: str | None = None
    metadata: dict[str, str] | None = None


class OAuthValidator(abc.ABC):
    """Application policy for validating PostgreSQL OAuth bearer tokens."""

    @abc.abstractmethod
    async def validate(
        self, token: str, username: str, issuer: str, required_scopes: str
    ) -> OAuthValidation:
        """Verify the token and report its authenticated identity."""


@dataclass(frozen=True)
class OAuthConfig:
    """Configure SASL OAUTHBEARER over TLS.

    By default, the validator's identity must match the requested role.
    Set `skip_usermapping` only when the validator authorizes that role itself.
    """

    issuer: str
    scope: str
    validator: OAuthValidator
    skip_usermapping: bool = False


__all__ = [
    "AuthSource",
    "LoginInfo",
    "OAuthConfig",
    "OAuthValidation",
    "OAuthValidator",
    "Password",
    "ScramVerifier",
    "ScramVerifierSource",
]
