import { useEffect, useRef, useState } from "react";
import { getMyTransactions, manageMySubscription } from "../../api";
import SubscriptionConfirmation from "./SubscriptionConfirmation";
import "../../styles/parent-dashboard/transactions.css";

const labels = {
  SUCCESS: "Successful",
  PENDING: "Pending",
  FAILED: "Failed",
  CANCELLED: "Cancelled",
  ACTIVE: "Active",
  EXPIRED: "Expired",
};

const managementLabels = {
  cancel: "Cancel",
  reactivate: "Reactivate",
  switch: "Switch Plan",
};

function isPaidPurchase(transaction) {
  return transaction.payment_status === "SUCCESS" && Number(transaction.amount_lkr) > 0;
}

function managementAction(transaction, activeSubscriptionId) {
  if (!isPaidPurchase(transaction) || !transaction.subscription_id) return null;
  if (transaction.expires_at) {
    const expiry = transaction.expires_at;
    const utcExpiry = /(?:Z|[+-]\d{2}:\d{2})$/.test(expiry) ? expiry : `${expiry}Z`;
    if (Date.parse(utcExpiry) <= Date.now()) return null;
  }
  if (transaction.subscription_status === "ACTIVE" && activeSubscriptionId === transaction.subscription_id) {
    return "cancel";
  }
  if (transaction.subscription_status === "CANCELLED" && transaction.remaining_credits > 0) {
    return activeSubscriptionId ? "switch" : "reactivate";
  }
  return null;
}

function formatDate(value) {
  return new Date(value).toLocaleDateString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
}

function expiryLabel(transaction) {
  if (transaction.expires_at) return formatDate(transaction.expires_at);
  const { payment_status: payment, subscription_status: subscription } = transaction;
  if (!subscription) return "Unavailable";
  if (subscription === "PENDING") return "Not applicable";
  return payment === "SUCCESS" || subscription === "ACTIVE" || subscription === "EXPIRED"
    ? "No expiry"
    : "Not applicable";
}

function Status({ value }) {
  return value ? (
    <span className="parent-transaction-status" data-status={value}>
      {labels[value]}
    </span>
  ) : "Unavailable";
}

export default function Transactions({
  purchasedOnly = false,
  subscriptionData,
  subscriptionLoading,
  subscriptionError,
  refreshSubscription,
}) {
  const [transactions, setTransactions] = useState(null);
  const [failed, setFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [updating, setUpdating] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [confirmation, setConfirmation] = useState(null);
  const [confirmationError, setConfirmationError] = useState("");
  const updateInFlight = useRef(false);
  const activeSubscriptionId = subscriptionData?.subscription?.subscription_id ?? null;
  const rows = purchasedOnly ? transactions?.filter(isPaidPurchase) : transactions;
  const headingId = purchasedOnly ? "purchased-subscriptions-heading" : "parent-transactions-heading";

  useEffect(() => {
    const controller = new AbortController();
    getMyTransactions(controller.signal)
      .then((rows) => {
        if (!controller.signal.aborted) setTransactions(rows);
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, [loadAttempt]);

  async function handleManagement() {
    if (!confirmation || updateInFlight.current) return;
    const { transaction, action, expectedActiveId } = confirmation;
    updateInFlight.current = true;
    setUpdating(true);
    setFeedback("");
    setConfirmationError("");
    try {
      await manageMySubscription(transaction.subscription_id, action, expectedActiveId);
      setConfirmation(null);
      setFeedback(
        action === "cancel"
          ? "Subscription cancelled. Your unused credits were kept."
          : "Subscription is active.",
      );
    } catch (error) {
      setConfirmationError(error.message || "Unable to update your subscription.");
    } finally {
      await refreshSubscription({ background: true });
      setTransactions(null);
      setLoadAttempt((attempt) => attempt + 1);
      setUpdating(false);
      updateInFlight.current = false;
    }
  }

  return (
    <section className="parent-transactions" aria-labelledby={headingId}>
      <h2 id={headingId}>{purchasedOnly ? "Purchased subscriptions" : "Transactions"}</h2>
      {feedback && <p role="status">{feedback}</p>}
      {confirmation && (
        <SubscriptionConfirmation
          action={confirmation.action}
          planName={confirmation.transaction.plan_name}
          remainingCredits={confirmation.transaction.remaining_credits}
          busy={updating}
          error={confirmationError}
          onDismiss={() => setConfirmation(null)}
          onConfirm={handleManagement}
        />
      )}
      {failed ? (
        <div className="parent-transactions-state">
          <p role="alert">Unable to load your transactions.</p>
          <button type="button" onClick={() => {
            setFailed(false);
            setLoadAttempt((attempt) => attempt + 1);
          }}>
            Try again
          </button>
        </div>
      ) : transactions === null ? (
        <p className="parent-transactions-state" role="status">Loading transactions…</p>
      ) : rows.length === 0 ? (
        <p className="parent-transactions-state">
          {purchasedOnly ? "You don’t have any purchased subscriptions yet." : "You don’t have any subscription transactions yet."}
        </p>
      ) : (
        <div className="parent-transactions-scroll" role="region" aria-label="Subscription transaction history" tabIndex={0}>
          <table>
            <thead>
              <tr>
                <th scope="col">Transaction ID</th>
                <th scope="col">Plan</th>
                <th scope="col">Purchase date</th>
                <th scope="col">Amount</th>
                <th scope="col">Currency</th>
                <th scope="col">Payment status</th>
                <th scope="col">Subscription status</th>
                <th scope="col">Expiry</th>
                <th scope="col">Remaining credits</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((transaction) => {
                const action = subscriptionData && !subscriptionLoading && !subscriptionError
                  ? managementAction(transaction, activeSubscriptionId)
                  : null;
                return (
                  <tr key={transaction.payment_id}>
                    <th scope="row">#{transaction.payment_id}</th>
                    <td>{transaction.plan_name ?? "Unavailable"}</td>
                    <td>{transaction.purchase_date
                      ? formatDate(transaction.purchase_date)
                      : <small>Attempted {formatDate(transaction.created_at)}</small>}</td>
                    <td>{Number(transaction.amount_lkr).toLocaleString(undefined, {
                      minimumFractionDigits: 2,
                      maximumFractionDigits: 2,
                    })}</td>
                    <td>{transaction.currency}</td>
                    <td><Status value={transaction.payment_status} /></td>
                    <td><Status value={transaction.subscription_status} /></td>
                    <td>{expiryLabel(transaction)}</td>
                    <td>{transaction.remaining_credits ?? "—"}</td>
                    <td>
                      {action && (
                        <button
                          type="button"
                          className="parent-transaction-action"
                          disabled={updating}
                          onClick={() => {
                            setConfirmationError("");
                            setConfirmation({ transaction, action, expectedActiveId: activeSubscriptionId });
                          }}
                        >
                          {managementLabels[action]}
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
