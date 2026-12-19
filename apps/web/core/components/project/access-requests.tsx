/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { useState } from "react";
import useSWR from "swr";
import { observer } from "mobx-react";
import { UserPlus } from "lucide-react";
import { Button } from "@plane/propel/button";
import { setToast, TOAST_TYPE } from "@plane/propel/toast";
import { EUserProjectRoles } from "@plane/types";
import { useMember } from "@/hooks/store/use-member";
import { attachmentReferences } from "@/services/attachment-reference.service";
import { SendProjectInvitationModal } from "./send-project-invitation-modal";

type Props = { projectId: string; workspaceSlug: string };

export const ProjectAccessRequests = observer(function ProjectAccessRequests({ workspaceSlug, projectId }: Props) {
  const [selected, setSelected] = useState<string>();
  const {
    project: { getProjectMemberDetails },
    workspace: { getWorkspaceMemberDetails },
  } = useMember();
  const {
    data: requests,
    mutate,
    error,
  } = useSWR(["project-access-requests", workspaceSlug, projectId], () =>
    attachmentReferences.pending(workspaceSlug, projectId)
  );

  async function dismiss(id: string) {
    try {
      await attachmentReferences.dismiss(workspaceSlug, projectId, id);
      await mutate();
    } catch {
      setToast({ type: TOAST_TYPE.ERROR, title: "Unable to dismiss the access request" });
    }
  }

  if (error)
    return (
      <p role="alert" className="text-13 text-danger-primary">
        Could not load access requests.
      </p>
    );
  const pending = requests?.filter((request) => {
    const role = getProjectMemberDetails(request.member_id, projectId)?.original_role;
    return !role || role === EUserProjectRoles.GUEST;
  });
  if (!pending?.length) return null;
  return (
    <section className="mb-5 text-13">
      <h2 className="mb-2 font-medium text-primary">Project access requests</h2>
      {pending.map((request) => (
        <div key={request.id} className="flex flex-wrap items-center justify-between gap-2 border-b border-subtle py-2">
          <span className="break-all text-secondary">{request.display_name}</span>
          <div className="flex flex-wrap items-center gap-2">
            {getProjectMemberDetails(request.member_id, projectId)?.original_role ? (
              <span className="text-tertiary">Limited guest access</span>
            ) : (
              <Button
                variant="secondary"
                disabled={!getWorkspaceMemberDetails(request.member_id)}
                onClick={() => setSelected(request.member_id)}
              >
                <UserPlus className="size-3.5" /> Add member
              </Button>
            )}
            <Button variant="secondary" onClick={() => void dismiss(request.id)}>
              Dismiss
            </Button>
          </div>
        </div>
      ))}
      {selected && (
        <SendProjectInvitationModal
          isOpen
          projectId={projectId}
          workspaceSlug={workspaceSlug}
          initialMemberId={selected}
          onSuccess={() => void mutate()}
          onClose={() => setSelected(undefined)}
        />
      )}
    </section>
  );
});
