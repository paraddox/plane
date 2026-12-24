/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

export type TInstanceEmailConfigurationKeys =
  | "EMAIL_HOST"
  | "EMAIL_PORT"
  | "EMAIL_HOST_USER"
  | "EMAIL_HOST_PASSWORD"
  | "EMAIL_USE_TLS"
  | "EMAIL_USE_SSL"
  | "EMAIL_FROM"
  | "ENABLE_SMTP";

export type TMailCertificate = {
  certificate: string;
  fingerprint: string;
  expires_at: string;
};

export type TMicrosoftSender = {
  tenant_id: string;
  client_id: string;
  sender: string;
  sender_name: string;
  fingerprint: string;
};

export type TMicrosoftMailSettings = {
  managed: boolean;
  active: (TMicrosoftSender & TMailCertificate) | null;
  pending: TMailCertificate | null;
};

export type TActivationRecipient = {
  id: string;
  name: string;
  email: string;
  submitted: boolean;
};

export type TActivationPreview = {
  workspace: string;
  site: string;
  can_send: boolean;
  skipped: number;
  recipients: TActivationRecipient[];
};
