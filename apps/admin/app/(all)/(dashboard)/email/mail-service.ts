/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 */

import { isAxiosError } from "axios";
import { InstanceService } from "@plane/services";

export const mailService = new InstanceService();

export function mailError(error: unknown, fallback: string): string {
  const data = isAxiosError(error) ? error.response?.data : error;
  if (!data || typeof data !== "object") return fallback;
  if (typeof data.error === "string") return data.error;
  if (typeof data.detail === "string") return data.detail;
  const [detail] = Object.values(data);
  if (Array.isArray(data) && typeof detail === "string") return detail;
  return Array.isArray(detail) && typeof detail[0] === "string" ? detail[0] : fallback;
}
