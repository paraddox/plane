/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { Link2 } from "lucide-react";
import { observer } from "mobx-react";

import { useTranslation } from "@plane/i18n";
import { TrashIcon } from "@plane/propel/icons";
import { setToast, TOAST_TYPE } from "@plane/propel/toast";
import { Tooltip } from "@plane/propel/tooltip";
import type { TIssueServiceType } from "@plane/types";
import { EIssueServiceType } from "@plane/types";
// ui
import { CustomMenu } from "@plane/ui";
import {
  convertBytesToSize,
  copyTextToClipboard,
  getFileExtension,
  getFileName,
  getFileURL,
  renderFormattedDate,
} from "@plane/utils";
// components
//
import { ButtonAvatars } from "@/components/dropdowns/member/avatar";
import { getFileIcon } from "@/components/icons";
// helpers
// hooks
import { useIssueDetail } from "@/hooks/store/use-issue-detail";
import { useMember } from "@/hooks/store/use-member";
import { usePlatformOS } from "@/hooks/use-platform-os";
import { attachmentReferences } from "@/services/attachment-reference.service";

type TIssueAttachmentsListItem = {
  workspaceSlug: string;
  projectId: string;
  issueId: string;
  attachmentId: string;
  disabled?: boolean;
  issueServiceType?: TIssueServiceType;
};

export const IssueAttachmentsListItem = observer(function IssueAttachmentsListItem(props: TIssueAttachmentsListItem) {
  const { t } = useTranslation();
  // props
  const {
    attachmentId,
    disabled,
    workspaceSlug,
    projectId,
    issueId,
    issueServiceType = EIssueServiceType.ISSUES,
  } = props;
  // store hooks
  const { getUserDetails } = useMember();
  const {
    attachment: { getAttachmentById },
    toggleDeleteAttachmentModal,
  } = useIssueDetail(issueServiceType);
  // derived values
  const attachment = attachmentId ? getAttachmentById(attachmentId) : undefined;
  const fileName = getFileName(attachment?.attributes.name ?? "");
  const fileExtension = getFileExtension(attachment?.attributes.name ?? "");
  const fileIcon = getFileIcon(fileExtension, 18);
  const fileURL = getFileURL(attachment?.asset_url ?? "");
  // hooks
  const { isMobile } = usePlatformOS();

  if (!attachment) return <></>;

  async function copyReference() {
    try {
      const path = await attachmentReferences.create(workspaceSlug, projectId, issueId, attachmentId);
      await copyTextToClipboard(window.location.origin + path);
      setToast({ type: TOAST_TYPE.SUCCESS, title: "Reference link copied" });
    } catch {
      setToast({ type: TOAST_TYPE.ERROR, title: "Unable to copy the attachment reference" });
    }
  }

  return (
    <div className="group flex h-11 items-center justify-between gap-3 pr-2 pl-9 hover:bg-surface-2">
      <a
        className="flex flex-1 items-center gap-3 truncate text-13"
        href={fileURL}
        target="_blank"
        rel="noopener noreferrer"
      >
        <div className="flex items-center gap-3">{fileIcon}</div>
        <Tooltip tooltipContent={`${fileName}.${fileExtension}`} isMobile={isMobile}>
          <p className="truncate font-medium text-secondary">{`${fileName}.${fileExtension}`}</p>
        </Tooltip>
        <span className="flex size-1.5 rounded-full bg-layer-1" />
        <span className="flex-shrink-0 text-placeholder">{convertBytesToSize(attachment.attributes.size)}</span>
      </a>

      <div className="flex items-center gap-3">
        {attachment?.created_by && (
          <>
            <Tooltip
              isMobile={isMobile}
              tooltipContent={`${
                getUserDetails(attachment?.created_by)?.display_name ?? ""
              } uploaded on ${renderFormattedDate(attachment.updated_at)}`}
            >
              <div className="flex items-center justify-center">
                <ButtonAvatars showTooltip userIds={attachment?.created_by} />
              </div>
            </Tooltip>
          </>
        )}

        <CustomMenu ellipsis closeOnSelect placement="bottom-end">
          <CustomMenu.MenuItem onClick={copyReference}>
            <div className="flex items-center gap-2">
              <Link2 className="size-3.5" />
              <span>Copy reference link</span>
            </div>
          </CustomMenu.MenuItem>
          {!disabled && (
            <CustomMenu.MenuItem
              onClick={() => {
                toggleDeleteAttachmentModal(attachmentId);
              }}
            >
              <div className="flex items-center gap-2">
                <TrashIcon className="h-3.5 w-3.5" strokeWidth={2} />
                <span>{t("common.actions.delete")}</span>
              </div>
            </CustomMenu.MenuItem>
          )}
        </CustomMenu>
      </div>
    </div>
  );
});
