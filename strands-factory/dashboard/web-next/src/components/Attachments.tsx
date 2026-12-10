/**
 * Chat attachment chips: the composer's (name, size, upload progress or error, remove) and a sent
 * message's (name and size), plus the overlay shown while files are dragged over the chat.
 */
import { ActionIcon, Progress } from "@mantine/core";
import { IconFile, IconUpload, IconX } from "@tabler/icons-react";
import type { ChatAttachment } from "../api/types";
import { formatBytes, type PendingAttachment } from "../lib/attachments";
import classes from "./Attachments.module.css";

export function ComposerAttachments({
  items,
  onRemove,
}: {
  items: PendingAttachment[];
  onRemove: (localId: number) => void;
}) {
  if (items.length === 0) return null;
  return (
    <ul className={classes.list} aria-label="Attached files">
      {items.map((a) => (
        <li key={a.localId} className={`${classes.chip} ${a.status === "error" ? classes.failed : ""}`}>
          <IconFile size={14} className={classes.icon} aria-hidden />
          <span className={classes.name} title={a.name}>
            {a.name}
          </span>
          <span className={classes.meta}>
            {a.status === "error" ? (
              <span role="alert">{a.error}</span>
            ) : a.status === "uploading" ? (
              `${Math.round(a.progress * 100)}%`
            ) : (
              formatBytes(a.size)
            )}
          </span>
          {a.status === "uploading" ? (
            <Progress
              className={classes.progress}
              value={a.progress * 100}
              size="xs"
              aria-label={`Uploading ${a.name}`}
            />
          ) : null}
          <ActionIcon
            size={20}
            radius="xl"
            variant="subtle"
            color="gray"
            onClick={() => onRemove(a.localId)}
            aria-label={`Remove ${a.name}`}
          >
            <IconX size={12} />
          </ActionIcon>
        </li>
      ))}
    </ul>
  );
}

export function SentAttachments({ items }: { items: ChatAttachment[] }) {
  return (
    <ul className={`${classes.list} ${classes.sent}`} aria-label="Attached files">
      {items.map((a) => (
        <li key={a.uploadId} className={classes.chip}>
          <IconFile size={14} className={classes.icon} aria-hidden />
          <span className={classes.name} title={a.name}>
            {a.name}
          </span>
          <span className={classes.meta}>{formatBytes(a.size)}</span>
        </li>
      ))}
    </ul>
  );
}

export function DropOverlay() {
  return (
    <div className={classes.drop} aria-hidden>
      <IconUpload size={22} />
      <span>Drop files to attach</span>
    </div>
  );
}
