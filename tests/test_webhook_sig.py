import hashlib
import hmac

from crp.config import settings
from crp.services.subscription.app import verify_signature


def test_signature_roundtrip():
    body = b'{"action":"opened"}'
    sig = "sha256=" + hmac.new(settings.github_webhook_secret.encode(), body,
                               hashlib.sha256).hexdigest()
    assert verify_signature(body, sig)
    assert not verify_signature(body, "sha256=" + "0" * 64)
    assert not verify_signature(body, None)
