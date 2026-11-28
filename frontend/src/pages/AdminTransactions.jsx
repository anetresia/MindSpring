import { useEffect, useState } from "react";
import { Ban, Check, Clock, CreditCard, Wallet, X } from "lucide-react";

import { getAdminTransactions } from "../api";
import AdminHeader from "../components/admin/AdminHeader";
import AdminSidebar from "../components/admin/AdminSidebar";
import "../styles/admin/admin-subscriptions.css";

const statuses = ["SUCCESS", "FAILED", "PENDING", "CANCELLED"];
const statusStyles = {
  SUCCESS: "status-active",
  FAILED: "status-inactive",
  CANCELLED: "status-inactive",
  ACTIVE: "status-active",
  EXPIRED: "status-inactive",
};

const cards = [
  ["Total Transactions", "total_transactions", CreditCard, "free"],
  ["Successful Transactions", "successful_transactions", Check, "books"],
  ["Failed Transactions", "failed_transactions", X, "premium"],
  ["Pending Transactions", "pending_transactions", Clock, "free"],
  ["Cancelled Transactions", "cancelled_transactions", Ban, "premium"],
  ["Gross successful-payment revenue", "total_revenue_lkr", Wallet, "books"],
];

const currency = new Intl.NumberFormat("en-LK", {
  style: "currency",
  currency: "LKR",
  currencyDisplay: "code",
});

export default function AdminTransactions() {
  const [search, setSearch] = useState("");
  const [status, setStatus] = useState("");
  const [result, setResult] = useState(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const data = await getAdminTransactions({ search, status, signal: controller.signal });
        if (!controller.signal.aborted) setResult(data);
      } catch (requestError) {
        if (!controller.signal.aborted) {
          setError(requestError.message);
        }
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }, 250);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [search, status]);

  function updateFilter(setFilter, value) {
    setLoading(true);
    setError("");
    setFilter(value);
  }

  return (
    <div className="admin-layout admin-subscription-layout">
      <AdminSidebar illustrated />
      <main className="admin-main">
        <AdminHeader title="Transaction Management" subtitle="Monitor parent subscription payments and video credit usage." />
        <div className="admin-subscription-content">
          <div className="admin-sub-section-heading">
            <h2 id="admin-transaction-totals">All-time transaction totals</h2>
          </div>
          <section className="admin-subscription-stats" aria-labelledby="admin-transaction-totals">
            {cards.map(([label, key, Icon, tone]) => {
              const value = result?.summary[key];
              return (
                <div key={key} className={`admin-sub-stat-card admin-sub-tone-${tone}`}>
                  <span className="admin-sub-stat-icon"><Icon aria-hidden="true" /></span>
                  <div>
                    <p>{label}</p>
                    <h3>{value == null ? "—" : key === "total_revenue_lkr" ? currency.format(value) : value}</h3>
                  </div>
                </div>
              );
            })}
          </section>

          <section className="admin-subscription-panel">
            <div className="admin-subscription-section">
              <div className="admin-sub-section-heading"><h2>Payment Transactions</h2></div>
              <div className="admin-sub-record-filters">
                <label>
                  Search transactions
                  <input type="search" placeholder="Parent name, email or payment ID" value={search}
                    onChange={(event) => updateFilter(setSearch, event.target.value)} />
                </label>
                <label>
                  Payment status
                  <select value={status} onChange={(event) => updateFilter(setStatus, event.target.value)}>
                    <option value="">All statuses</option>
                    {statuses.map((value) => <option key={value} value={value}>{value}</option>)}
                  </select>
                </label>
              </div>

              {loading && <p className="admin-subscription-loading" role="status">Loading transactions…</p>}
              {error && <div className="admin-subscription-error" role="alert">{error}</div>}
              {!loading && !error && result?.transactions.length === 0 && (
                <p className="admin-subscription-empty">
                  {search.trim() || status ? "No transactions match your filters." : "No payment transactions found."}
                </p>
              )}
              {!loading && !error && result?.transactions.length > 0 && (
                <div className="table-responsive admin-sub-table-wrapper" tabIndex={0}
                  role="region" aria-label="Payment transactions">
                  <table className="admin-sub-table">
                    <thead>
                      <tr>
                        {["Payment ID", "Parent", "Email", "Plan", "Amount", "Provider", "Payment Status",
                          "Subscription Status", "Expiry", "Date", "Total Credits", "Used Credits",
                          "Remaining Credits"].map((label) => (
                          <th scope="col" key={label}>{label}</th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {result.transactions.map((transaction) => (
                        <tr key={transaction.payment_id}>
                          <td>{transaction.payment_id}</td>
                          <td>{transaction.parent_name ?? "—"}</td>
                          <td>{transaction.parent_email ?? "—"}</td>
                          <td>{transaction.plan_name ?? "—"}</td>
                          <td>{currency.format(transaction.amount_lkr)}</td>
                          <td>{transaction.provider.toLowerCase() === "stripe" ? "Stripe" : transaction.provider}</td>
                          <td><span className={`admin-plan-status ${statusStyles[transaction.status] ?? ""}`}>{transaction.status}</span></td>
                          <td>
                            {transaction.subscription_status ? (
                              <span className={`admin-plan-status ${statusStyles[transaction.subscription_status] ?? ""}`}>
                                {transaction.subscription_status}
                              </span>
                            ) : "—"}
                          </td>
                          <td>{transaction.expires_at
                            ? new Date(transaction.expires_at).toLocaleDateString("en-LK")
                            : transaction.subscription_status && transaction.subscription_status !== "PENDING" &&
                              (transaction.status === "SUCCESS" || transaction.subscription_status === "ACTIVE")
                              ? "No expiry" : "—"}</td>
                          <td>{new Date(transaction.payment_date).toLocaleString("en-LK")}</td>
                          <td>{transaction.total_credits}</td>
                          <td>{transaction.used_credits}</td>
                          <td>{transaction.remaining_credits ?? "—"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          </section>
        </div>
      </main>
    </div>
  );
}
