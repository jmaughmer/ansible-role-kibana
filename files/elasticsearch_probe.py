#!/usr/bin/env python3
"""Probe Elasticsearch without returning response or error text.

Only an integer loop index, HTTP status, a strict numeric version, and a
boolean identity result are emitted.  Credentials and response bodies stay in
the process; Ansible receives no raw reason phrase, header, or error message.
"""

import base64
import json
import re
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
    warnings.simplefilter("ignore")
    index = 0
    status = -1
    version = ""
    identity_ok = False
    try:
        payload = {}
        if not sys.stdin.isatty():
            try:
                payload = json.load(sys.stdin)
            except (TypeError, ValueError):
                payload = {}
        index = int(payload.get("index", 0))
        url = payload["url"]
        headers = payload.get("headers", {})
        username = payload.get("username", "") or ""
        password = payload.get("password", "") or ""
        force_basic_auth = as_bool(payload.get("force_basic_auth"), False)
        auth = payload.get("auth", "")
        expected_username = payload.get("expected_username", "") or ""
        validate_certs = as_bool(payload.get("validate_certs"), True)
        ca_file = payload.get("ca_file", "") or ""
        timeout = float(payload.get("timeout", "30"))

        request = urllib.request.Request(url)
        for name, value in headers.items():
            request.add_header(str(name), str(value))
        if force_basic_auth and username:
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
            status = int(error.code)
            body = error.read()
            error.close()

        if status == 200:
            try:
                document = json.loads(body.decode("utf-8"))
                candidate = str(document.get("version", {}).get("number", ""))
                if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", candidate):
                    version = candidate
                if auth == "basic":
                    identity_ok = document.get("username") == expected_username
                else:
                    identity_ok = document.get("service") == "elastic/kibana"
            except (AttributeError, UnicodeDecodeError, ValueError, TypeError):
                version = ""
                identity_ok = False
    except Exception:
        # Do not include exception text: it may contain a URL, header, or
        # server-provided reason phrase.
        status = -1
        version = ""
        identity_ok = False

    sys.stdout.write(json.dumps({
        "index": index,
        "status": status,
        "version": version,
        "identity_ok": identity_ok,
    }, sort_keys=True))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
