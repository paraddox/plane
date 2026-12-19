/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { useEffect, useState } from "react";
import { Link } from "react-router";
import { ArrowUpRight, Download, FileLock2, FileText, RefreshCw } from "lucide-react";
import { Button } from "@plane/propel/button";
import { PageHead } from "@/components/core/page-title";
import { attachmentReferences } from "@/services/attachment-reference.service";
import type { TAttachmentReference } from "@/services/attachment-reference.service";
import type { Route } from "./+types/page";

function Attachment({ workspace, id }: { workspace: string; id: string }) {
  const [file, setFile] = useState<TAttachmentReference>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [failedPreview, setFailedPreview] = useState(false);

  useEffect(() => {
    let current = true;
    async function openReference() {
      try {
        const result = await attachmentReferences.open(workspace, id);
        if (current) setFile(result);
      } catch {
        if (current) setError("This attachment is unavailable.");
      }
    }
    void openReference();
    return () => {
      current = false;
    };
  }, [workspace, id]);

  async function requestAccess() {
    setBusy(true);
    setError("");
    try {
      setFile(await attachmentReferences.requestAccess(workspace, id));
    } catch {
      setError("Could not request project access. Refresh and try again.");
    } finally {
      setBusy(false);
    }
  }

  const download = attachmentReferences.download(workspace, id);
  return (
    <main className="h-full w-full overflow-y-auto p-5 md:p-8">
      <PageHead title="Project attachment" />
      <div className="mx-auto flex max-w-4xl flex-col items-start gap-4">
        {!file && !error && (
          <span role="status" className="text-13 text-secondary">
            Opening attachment...
          </span>
        )}
        {file?.restricted && (
          <>
            <h1 className="flex items-center gap-2 text-18 font-medium text-primary">
              <FileLock2 className="size-5 shrink-0" /> Attachment from another project
            </h1>
            <p className="text-14 text-secondary">You don't have access to this attachment.</p>
            {file.requested ? (
              <span role="status" className="text-14 text-secondary">
                Project access requested
              </span>
            ) : (
              <Button onClick={requestAccess} disabled={busy}>
                Request project access
              </Button>
            )}
          </>
        )}
        {file && !file.restricted && (
          <>
            <h1 className="flex max-w-full items-center gap-2 text-18 font-medium text-primary">
              <FileText className="size-5 shrink-0" />
              <span className="break-all">{file.name}</span>
            </h1>
            <div className="flex w-full flex-wrap items-center justify-between gap-3 text-14 text-accent-primary">
              <Link
                to={`/${workspace}/browse/${file.work_item}/`}
                className="flex items-center gap-1 break-all hover:underline"
              >
                {file.project} / {file.work_item} <ArrowUpRight className="size-4 shrink-0" />
              </Link>
              <a className="flex items-center gap-1 hover:underline" href={download} download>
                <Download className="size-4" /> Download
              </a>
            </div>
            {file.image && !failedPreview && (
              <img
                src={download}
                alt={file.name}
                className="max-h-[70vh] max-w-full object-contain"
                onError={() => setFailedPreview(true)}
              />
            )}
            {file.image && failedPreview && <p className="text-13 text-secondary">Preview unavailable</p>}
          </>
        )}
        {error && (
          <p role="alert" className="text-14 text-danger-primary">
            {error}
          </p>
        )}
        {(error || file?.restricted) && (
          <Button variant="secondary" onClick={() => window.location.reload()}>
            <RefreshCw className="size-3.5" /> Refresh
          </Button>
        )}
      </div>
    </main>
  );
}

export default function AttachmentReferencePage({ params }: Route.ComponentProps) {
  return (
    <Attachment
      key={`${params.workspaceSlug}:${params.referenceId}`}
      workspace={params.workspaceSlug}
      id={params.referenceId}
    />
  );
}
