# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from django.core.mail import EmailMultiAlternatives
from django.core.management import BaseCommand, CommandError
from django.template.loader import render_to_string
from django.utils.html import strip_tags

# Module imports
from plane.license.utils.mail import email_connection


class Command(BaseCommand):
    """Send a test message using the configured email provider."""

    def add_arguments(self, parser):
        # Positional argument
        parser.add_argument("to_email", type=str, help="receiver's email")

    def handle(self, *args, **options):
        receiver_email = options.get("to_email")

        if not receiver_email:
            raise CommandError("Receiver email is required")

        # Prepare email details
        subject = "Test email from Plane"

        html_content = render_to_string("emails/test_email.html")
        text_content = strip_tags(html_content)

        self.stdout.write(self.style.SUCCESS("Trying to send test email..."))

        # Send the email
        try:
            connection, sender = email_connection(timeout=30)
            msg = EmailMultiAlternatives(
                subject=subject,
                body=text_content,
                from_email=sender,
                to=[receiver_email],
                connection=connection,
            )
            msg.attach_alternative(html_content, "text/html")
            accepted = msg.send()
        except Exception as exc:
            raise CommandError(f"Could not send the test email: {exc}") from exc
        if accepted != 1:
            raise CommandError("The provider did not accept the test message.")
        self.stdout.write(self.style.SUCCESS("Test email accepted by provider"))
