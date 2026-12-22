"""google-auth credentials whose every refresh goes through the token file:
the proactive one in `auth.load_credentials` and the retry the HTTP
transport starts itself on a 401."""

from __future__ import annotations

from google.oauth2.credentials import Credentials

from . import token_file


class SavedCredentials(Credentials):
    # Set by `auth.load_credentials` after construction.
    token_path = None
    account = None
    lock_wait_seconds = None

    def refresh(self, request):
        with token_file.token_lock(self.token_path, self.lock_wait_seconds):
            token_file.sweep_stale_temps(self.token_path)
            if self._adopt_saved_token():
                return
            used_refresh_token = self.refresh_token
            super().refresh(request)
            try:
                self._save(used_refresh_token)
            except Exception as e:
                token_file.warn(
                    f"Refreshed the token for '{self.account}' but could not "
                    f"persist it to {self.token_path}: {e}. Continuing with the "
                    "in-memory token; the next call will refresh again."
                )

    def _same_grant(self, data, refresh_token):
        return (data.get("refresh_token"), data.get("client_id")) == (refresh_token, self.client_id)

    def _adopt_saved_token(self) -> bool:
        """True if another process already saved a different, live token
        for the same grant; use it instead of refreshing again."""
        try:
            data = token_file.read_token(self.token_path)
        except (OSError, ValueError):
            return False
        token = data.get("token")
        expiry = token_file.parse_expiry(data)
        if not (token and expiry and token != self.token and self._same_grant(data, self.refresh_token)):
            return False
        previous = (self.token, self.expiry)
        self.token, self.expiry = token, expiry
        if self.expired:
            self.token, self.expiry = previous
            return False
        return True

    def _save(self, used_refresh_token):
        # Re-read so every field on disk now survives, and so a login that
        # landed during the refresh is not overwritten with the old grant.
        data = token_file.read_token(self.token_path)
        if not self._same_grant(data, used_refresh_token):
            token_file.warn(
                f"The token file for '{self.account}' was re-authorized during the refresh; leaving it alone."
            )
            return
        data["token"] = self.token
        data["refresh_token"] = self.refresh_token
        if self.expiry:
            data["expiry"] = self.expiry.isoformat()  # naive UTC, no suffix
        else:
            data.pop("expiry", None)
        token_file.write_token(self.token_path, data)
