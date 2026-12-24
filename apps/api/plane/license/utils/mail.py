# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import os
from email.utils import formataddr

from django.conf import settings
from django.core.mail import get_connection

from plane.license.utils.instance_value import get_configuration_value, get_email_configuration
from plane.license.utils.microsoft365 import GraphEmailBackend, MailError, check_expiration, load_config


def is_email_configured():
    if settings.SKIP_ENV_VAR:
        try:
            config = load_config()
            if config:
                check_expiration(config)
                return True
        except MailError:
            return False
    (host,) = get_configuration_value([{"key": "EMAIL_HOST", "default": os.environ.get("EMAIL_HOST")}])
    return bool(host)


def graph_sender(config):
    return formataddr((config.get("sender_name", ""), config["sender"]))


def email_connection(*, timeout=None):
    if settings.SKIP_ENV_VAR:
        config = load_config()
        if config:
            check_expiration(config)
            return GraphEmailBackend(config), graph_sender(config)

    host, user, password, port, tls, ssl, sender = get_email_configuration()
    if not host:
        raise MailError("Email delivery is disabled.")
    connection = get_connection(
        host=host,
        port=int(port),
        username=user,
        password=password,
        use_tls=tls == "1",
        use_ssl=ssl == "1",
        timeout=timeout,
    )
    return connection, sender
