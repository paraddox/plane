/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { API_BASE_URL } from "@plane/constants";
import { APIService } from "@/services/api.service";

export type TAttachmentReference =
  | { restricted: true; requested: boolean }
  | { restricted: false; name: string; project: string; work_item: string; image: boolean };

export type TProjectAccessRequest = { id: string; member_id: string; display_name: string };

class AttachmentReferenceService extends APIService {
  constructor() {
    super(API_BASE_URL);
  }

  private path(workspace: string, reference: string) {
    return `/api/workspaces/${encodeURIComponent(workspace)}/file-references/${encodeURIComponent(reference)}/`;
  }

  async create(workspace: string, project: string, issue: string, asset: string): Promise<string> {
    const url = `/api/workspaces/${encodeURIComponent(workspace)}/projects/${project}/issues/${issue}/attachments/${asset}/reference/`;
    return (await this.post(url, {})).data.path;
  }

  async open(workspace: string, reference: string): Promise<TAttachmentReference> {
    return (await this.get(this.path(workspace, reference))).data;
  }

  download(workspace: string, reference: string): string {
    return `${API_BASE_URL}${this.path(workspace, reference)}?download=1`;
  }

  async requestAccess(workspace: string, reference: string): Promise<TAttachmentReference> {
    return (await this.post(this.path(workspace, reference), {})).data;
  }

  private requestsPath(workspace: string, project: string) {
    return `/api/workspaces/${encodeURIComponent(workspace)}/projects/${project}/access-requests/`;
  }

  async pending(workspace: string, project: string): Promise<TProjectAccessRequest[]> {
    return (await this.get(this.requestsPath(workspace, project))).data;
  }

  async dismiss(workspace: string, project: string, request: string): Promise<void> {
    await this.delete(`${this.requestsPath(workspace, project)}${request}/`);
  }
}

export const attachmentReferences = new AttachmentReferenceService();
