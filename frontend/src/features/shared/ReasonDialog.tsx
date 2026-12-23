import { useState, type ReactNode } from "react";
import { describeError, isApiError } from "@/api/errors";
import { Modal } from "@/design/overlay";
import { Button, Field, Input, Textarea } from "@/design/primitives";
import { UnsupportedState } from "@/design/states";

/** The server's Change model: reason is required, 1–500 characters after trimming. */
export const REASON_MAX = 500;

/**
 * Confirmation for a versioned administrative change. The reason is recorded by the server in the
 * audit history; a stale version comes back as 409 and is shown, never retried automatically.
 */
export function ReasonDialog({
  title,
  description,
  confirmLabel,
  danger,
  children,
  confirmText,
  disabled,
  onConfirm,
  onClose,
}: {
  title: ReactNode;
  description?: ReactNode;
  confirmLabel: string;
  danger?: boolean;
  children?: ReactNode;
  /** When set, the user must type this exact text to enable the action. */
  confirmText?: string;
  disabled?: boolean;
  onConfirm: (reason: string) => Promise<unknown>;
  onClose: () => void;
}) {
  const [reason, setReason] = useState("");
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const trimmed = reason.trim();
  const ready = trimmed.length >= 1 && trimmed.length <= REASON_MAX && (!confirmText || typed === confirmText) && !disabled;

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await onConfirm(trimmed);
      onClose();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(o) => !o && !busy && onClose()}
      title={title}
      description={description}
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={busy}>Cancel</Button>
          <Button variant={danger ? "danger" : "primary"} disabled={!ready} loading={busy} onClick={() => void submit()}>{confirmLabel}</Button>
        </>
      }
    >
      <div className="space-y-3">
        {children}
        <Field label="Reason" htmlFor="reason-dialog" hint="Recorded in the audit log with your name." error={trimmed.length > REASON_MAX ? `At most ${REASON_MAX} characters` : undefined}>
          <Textarea id="reason-dialog" rows={2} value={reason} onChange={(e) => setReason(e.target.value)} maxLength={REASON_MAX + 50} />
        </Field>
        {confirmText ? (
          <Field label={`Type ${confirmText} to confirm`} htmlFor="reason-dialog-confirm">
            <Input id="reason-dialog-confirm" className="font-mono" value={typed} onChange={(e) => setTyped(e.target.value)} autoComplete="off" />
          </Field>
        ) : null}
        {error ? (
          isApiError(error) && error.kind === "unsupported" ? (
            <UnsupportedState compact gap={"gap" in error ? String((error as { gap: string }).gap) : undefined}>{error.message}</UnsupportedState>
          ) : (
            <p role="alert" className="text-xs text-danger">
              {describeError(error)}
              {isApiError(error) && error.status === 409 ? " Someone else may have changed this; close and reopen to load the current version." : ""}
            </p>
          )
        ) : null}
      </div>
    </Modal>
  );
}
