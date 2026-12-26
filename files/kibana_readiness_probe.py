#!/usr/bin/env python3
"""Return only readiness metadata; never emit response or error text.

The role uses this small stdlib probe instead of a failed ``uri`` task because
Ansible's verbose retry/error callbacks can expose a module's raw ``msg`` even
when the task has ``no_log: true``.  Credentials arrive through the environment
and are used only to construct the request.
"""

import base64
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
import warnings


def as_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def main():
    # In particular, do not print exception strings: they can contain a URL,
    # an Authorization header, or a server-provided reason phrase.
    warnings.simplefilter("ignore")
    status = -1
    ready = False
    try:
        # Ansible passes this JSON through the command module's stdin, keeping
        # credentials out of both the process arguments and shell EXEC lines.
        payload = {}
        if not sys.stdin.isatty():
            try:
                payload = json.load(sys.stdin)
            except (TypeError, ValueError):
                payload = {}

        def setting(environment_name, key, default=None):
            return payload.get(key, os.environ.get(environment_name, default))

        url = setting("KBN_STATUS_URL", "url")
        if not url:
            raise ValueError("missing readiness URL")
        username = setting("KBN_STATUS_USERNAME", "username", "") or ""
        password = setting("KBN_STATUS_PASSWORD", "password", "") or ""
        validate_certs = as_bool(
            setting("KBN_STATUS_VALIDATE_CERTS", "validate_certs"), True
        )
        ca_file = setting("KBN_STATUS_CA_FILE", "ca_file", "") or ""
        timeout = float(setting("KBN_STATUS_TIMEOUT", "timeout", "30"))

        request = urllib.request.Request(url)
        if username:
            token = base64.b64encode(
                (username + ":" + password).encode("utf-8")
            ).decode("ascii")
            request.add_header("Authorization", "Basic " + token)

        context = None
        if url.lower().startswith("https:"):
            context = ssl.create_default_context(cafile=ca_file or None)
            if not validate_certs:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE

        try:
            if context is None:
                response = urllib.request.urlopen(request, timeout=timeout)
            else:
                response = urllib.request.urlopen(
                    request, timeout=timeout, context=context
                )
            with response:
                status = int(response.getcode())
                body = response.read()
        except urllib.error.HTTPError as error:
            # HTTPError is a response, not a reason to expose its msg/body.
            status = int(error.code)
            body = error.read()
            error.close()

        if status == 200:
            try:
                payload = json.loads(body.decode("utf-8"))
                ready = (
                    payload.get("status", {}).get("overall", {}).get("level")
                    == "available"
                )
            except (AttributeError, UnicodeDecodeError, ValueError, TypeError):
                ready = False
    except Exception:
        # Connection, TLS, DNS, and malformed-response failures all have the
        # same safe representation.  The role's assertion owns the failure.
        status = -1
        ready = False

    sys.stdout.write(json.dumps({"status": status, "ready": ready}, sort_keys=True))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
