/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

// plane imports
import { MAX_FILE_SIZE } from "@plane/constants";
// hooks
import { useInstance } from "@/hooks/store/use-instance";

type TReturnProps = {
  maxFileSize: number;
};

export const useFileSize = (kind: "file" | "attachment" = "file"): TReturnProps => {
  // store hooks
  const { config } = useInstance();

  const defaultLimit = config?.file_size_limit ?? MAX_FILE_SIZE;
  return { maxFileSize: kind === "attachment" ? (config?.attachment_size_limit ?? defaultLimit) : defaultLimit };
};
