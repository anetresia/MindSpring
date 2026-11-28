import { useEffect, useId, useRef } from "react";
import { ArrowRightLeft, CircleX, LoaderCircle, RotateCcw } from "lucide-react";

const actions = {
  cancel: {
    icon: CircleX,
    title: "Cancel subscription?",
    description: "Your unused credits and payment history will be kept. No refund will be issued.",
    confirmLabel: "Cancel subscription",
  },
  reactivate: {
    icon: RotateCcw,
    title: "Reactivate subscription?",
    description: "You can use your remaining credits again without making another payment.",
    confirmLabel: "Reactivate",
  },
  switch: {
    icon: ArrowRightLeft,
    title: "Switch plans?",
    description: "Your current plan will be cancelled and its unused credits will be kept. The selected plan will use its existing credits.",
    confirmLabel: "Switch plan",
  },
};

export default function SubscriptionConfirmation({
  action, planName, remainingCredits, busy, error, onDismiss, onConfirm,
}) {
  const dialog = useRef(null);
  const titleId = useId();
  const descriptionId = useId();
  const { icon: Icon, title, description, confirmLabel } = actions[action];

  useEffect(() => {
    const element = dialog.current;
    element.showModal();
    return () => element.close();
  }, []);

  return (
    <dialog
      ref={dialog}
      className="parent-subscription-confirmation"
      data-action={action}
      aria-labelledby={titleId}
      aria-describedby={descriptionId}
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) onDismiss();
      }}
    >
      <div className="parent-subscription-confirmation-icon">
        <Icon size={24} aria-hidden="true" />
      </div>
      <h2 id={titleId}>{title}</h2>
      <p id={descriptionId}>{description}</p>
      <div className="parent-subscription-confirmation-plan">
        <strong>{planName || "Selected plan"}</strong>
        <span>Remaining credits: {remainingCredits ?? "Unavailable"}</span>
      </div>
      {error && <p className="parent-subscription-confirmation-error" role="alert">{error}</p>}
      {busy && (
        <p className="parent-subscription-confirmation-progress" role="status">
          <LoaderCircle size={16} aria-hidden="true" /> Updating subscription…
        </p>
      )}
      <div className="parent-subscription-confirmation-actions">
        <button type="button" disabled={busy} onClick={onDismiss}>Go back</button>
        <button type="button" disabled={busy} onClick={onConfirm}>{confirmLabel}</button>
      </div>
    </dialog>
  );
}
