
import { useCallback, useEffect, useRef, useState } from "react";
import { CalendarDays, Check, Clock, Mail, MailOpen, RefreshCw, Search, Send } from "lucide-react";
import AdminSidebar from "../components/admin/AdminSidebar";
import AdminHeader from "../components/admin/AdminHeader";
import { API_URL, getAuthHeaders } from "../api";
import "../styles/admin/admin-contact.css";

const emailStatusLabels = {
  accepted: "Accepted by mail server",
  failed: "Email failed",
  sending: "Sending",
  uncertain: "Outcome uncertain",
  unknown: "Historical status unknown",
};

const deliveryReasons = {
  attempt_in_progress: "An email attempt is already in progress.",
  stale_reply_revision: "Another admin changed this reply. Reopen the message before editing or resending.",
  cooldown: "Wait until the next eligible retry time.",
  rate_limit: "This message has reached its daily resend limit.",
  attempt_limit: "This reply has reached its attempt limit.",
  smtp_configuration: "Email configuration or authentication needs attention.",
  recipient_rejected: "The mail server rejected the recipient.",
  smtp_rejected: "The mail server rejected the email.",
  database_outcome_unconfirmed: "The request outcome could not be confirmed. Check the saved email status.",
};

async function requestApi(path, options = {}) {
  const response = await fetch(`${API_URL}${path}`, {
    ...options,
    headers: {
      ...getAuthHeaders(true),
      ...(options.headers || {}),
    },
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data?.detail;
    const message = typeof detail === "string"
      ? detail
      : deliveryReasons[detail?.reason] || "The request could not be completed.";
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }
  return data;
}

function AdminContact() {
  const [messages, setMessages] = useState([]);
  const [selectedMessage, setSelectedMessage] = useState(null);
  const [reply, setReply] = useState("");
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState("All");

  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const replyInFlight = useRef(false);
  const resendRequest = useRef(null);
  const mutationVersion = useRef(0);
  const [draftRevision, setDraftRevision] = useState(null);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");

  const loadMessages = useCallback(async (background = false) => {
    const version = mutationVersion.current;
    try {
      if (!background) {
        setLoading(true);
        setError("");
      }

      const data = await requestApi("/admin/contact-messages/");
      if (version !== mutationVersion.current) return;

      const list = Array.isArray(data) ? data : [];
      const pending = resendRequest.current;
      if (pending) {
        const updated = list.find((item) => item.id === pending.id);
        if (updated && (
          updated.reply_revision !== pending.revision ||
          (updated.email_attempt_count > pending.count && updated.email_status !== "sending")
        )) {
          resendRequest.current = null;
        }
      }
      setMessages(list);

      setSelectedMessage((previous) => {
        if (!previous) return null;

        return (
          list.find((item) => item.id === previous.id) || null
        );
      });
    } catch (err) {
      console.error("Contact messages loading error:", err);
      if (!background) setError(err.message || "Unable to load contact messages.");
    } finally {
      if (!background) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const timer = setTimeout(() => loadMessages(), 0);
    return () => clearTimeout(timer);
  }, [loadMessages]);

  useEffect(() => {
    if (!selectedMessage || saving) return;
    const { email_status: status, retry_available_at: retryAt } = selectedMessage;
    if (status !== "sending" && !retryAt) return;
    const delay = status === "sending"
      ? 5000
      : Math.max(1000, new Date(retryAt).getTime() - Date.now());
    const timer = setInterval(() => {
      if (!replyInFlight.current) loadMessages(true);
    }, delay);
    return () => clearInterval(timer);
  }, [loadMessages, saving, selectedMessage]);

  function openMessage(message) {
    setSelectedMessage(message);
    setReply(message.admin_reply || "");
    setDraftRevision(message.reply_revision ?? null);
    setError("");
    setSuccess("");
  }

  function applyReplyResult(messageId, result, changes) {
    const updateMessage = (message) => {
      if (message?.id !== messageId || message.reply_revision > result.reply_revision) {
        return message;
      }
      return { ...message, ...result, ...changes };
    };
    setMessages((previous) => previous.map(updateMessage));
    setSelectedMessage(updateMessage);
  }

  async function handleReplySubmit(event) {
    event.preventDefault();

    if (!selectedMessage || replyInFlight.current) return;

    if (!reply.trim()) {
      setError("Please enter a reply.");
      return;
    }

    const messageId = selectedMessage.id;
    replyInFlight.current = true;
    mutationVersion.current += 1;

    try {
      setSaving(true);
      setError("");
      setSuccess("");

      const result = await requestApi(
        `/admin/contact-messages/${messageId}/reply`,
        {
          method: "PUT",
          headers: {
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            admin_reply: reply.trim(),
            reply_revision: draftRevision,
          }),
        }
      );

      if (result?.skipped) {
        setSuccess("This reply was already saved. No new email was attempted.");
      } else if (result?.email_status === "accepted") {
        setSuccess("Reply saved and email accepted by the mail server.");
      } else if (result?.email_status === "failed") {
        setError("Reply saved, but email delivery failed.");
      } else {
        setError("Email delivery status could not be confirmed.");
      }

      if (result?.contact_message_id === messageId) {
        applyReplyResult(messageId, result);
        setDraftRevision(result.reply_revision);
      }
    } catch (err) {
      setError(err.message || "Unable to send reply.");
      await loadMessages(true);
    } finally {
      replyInFlight.current = false;
      setSaving(false);
    }
  }

  async function handleResendEmail() {
    if (!selectedMessage?.can_resend || replyInFlight.current) return;
    const { id, reply_revision: revision, email_attempt_count: count } = selectedMessage;
    replyInFlight.current = true;
    mutationVersion.current += 1;
    setSaving(true);
    setError("");
    setSuccess("");

    try {
      if (resendRequest.current?.id !== id || resendRequest.current?.revision !== revision) {
        resendRequest.current = { id, revision, count, key: crypto.randomUUID() };
      }
      const result = await requestApi(`/admin/contact-messages/${id}/reply/resend-email`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": resendRequest.current.key,
        },
        body: JSON.stringify({ reply_revision: revision }),
      });
      if (result.attempt_status !== "sending") resendRequest.current = null;
      if (result.reply_revision === revision) {
        applyReplyResult(id, result);
      } else {
        await loadMessages(true);
      }
    } catch (err) {
      if (err.status && err.status < 500) resendRequest.current = null;
      setError(err.message || "Unable to confirm the resend outcome.");
      await loadMessages(true);
    } finally {
      replyInFlight.current = false;
      setSaving(false);
    }
  }

  const filteredMessages = messages.filter((message) => {
    const searchText = search.toLowerCase();

    const matchesSearch =
      (message.name || "").toLowerCase().includes(searchText) ||
      (message.email || "").toLowerCase().includes(searchText) ||
      (message.subject || "").toLowerCase().includes(searchText) ||
      (message.message || "").toLowerCase().includes(searchText);

    const matchesFilter =
      filter === "All" || message.status === filter;

    return matchesSearch && matchesFilter;
  });

  const unreadCount = messages.filter(
    (message) => message.status !== "Replied"
  ).length;

  const repliedCount = messages.filter(
    (message) => message.status === "Replied"
  ).length;

  function formatDate(date) {
    if (!date) return "Date unavailable";

    return new Date(date).toLocaleString();
  }

  return (
    <div className="admin-layout admin-contact-layout">
      <AdminSidebar illustrated />

      <main className="admin-main">
        <AdminHeader
          title="Contact Messages"
          subtitle="View and manage messages from parents and users."
        />
        <div className="admin-contact-page">
          <div className="contact-stats">
            <div className="contact-stat-card">
              <span className="contact-stat-icon"><Mail aria-hidden="true" /></span>
              <div>Total Messages<strong>{messages.length}</strong></div>
            </div>

            <div className="contact-stat-card">
              <span className="contact-stat-icon"><Clock aria-hidden="true" /></span>
              <div>Pending<strong>{unreadCount}</strong></div>
            </div>

            <div className="contact-stat-card">
              <span className="contact-stat-icon"><Check aria-hidden="true" /></span>
              <div>Replied<strong>{repliedCount}</strong></div>
            </div>
          </div>

          {error && (
            <div className="contact-alert contact-alert-error" role="alert">
              {error}
            </div>
          )}

          {success && (
            <div className="contact-alert contact-alert-success" role="status">
              {success}
            </div>
          )}

          <section className="contact-workspace" aria-labelledby="contact-messages-heading">
            <div className="contact-workspace-header">
              <div>
                <h2 id="contact-messages-heading">Messages</h2>
                <p>View and reply to messages from parents.</p>
              </div>
              <div className="contact-toolbar">
                <label className="contact-search">
                  <Search aria-hidden="true" />
                  <input
                    type="text"
                    aria-label="Search messages"
                    placeholder="Search by name, email or subject..."
                    value={search}
                    onChange={(event) => setSearch(event.target.value)}
                  />
                </label>

                <select
                  aria-label="Filter messages by status"
                  value={filter}
                  onChange={(event) => setFilter(event.target.value)}
                >
                  <option value="All">All Messages</option>
                  <option value="Unread">Awaiting Reply</option>
                  <option value="Replied">Replied</option>
                </select>
                <button
                  type="button"
                  className="contact-refresh-btn"
                  onClick={() => loadMessages()}
                  disabled={loading || saving}
                >
                  <RefreshCw aria-hidden="true" /> Refresh
                </button>
              </div>
            </div>

            {loading ? (
              <div className="contact-empty">
                Loading contact messages...
              </div>
            ) : filteredMessages.length === 0 ? (
              <div className="contact-empty">
                <Mail aria-hidden="true" />
                <h3>No contact messages found</h3>
                <p>
                  Messages submitted through the Contact Us form
                  will appear here.
                </p>
              </div>
            ) : (
              <div className="contact-content">
                <section className="contact-message-list" aria-label={`${filteredMessages.length} messages`}>
                  {filteredMessages.map((message) => (
                    <button
                      type="button"
                      key={message.id}
                      className={`contact-message-item ${
                        selectedMessage?.id === message.id
                          ? "selected"
                          : ""
                      }`}
                      aria-pressed={selectedMessage?.id === message.id}
                      onClick={() => openMessage(message)}
                      disabled={saving}
                    >
                      <span className="contact-avatar" aria-hidden="true">
                        {(message.name || "?").charAt(0).toUpperCase()}
                      </span>
                      <span className="contact-message-summary">
                        <strong>{message.name}</strong>
                        <span className="contact-message-subject">
                          {message.subject || message.message}
                        </span>
                        <span className="contact-message-email">{message.email}</span>
                      </span>
                      <span className="contact-message-meta">
                        <small>{formatDate(message.created_at)}</small>
                        <span
                          className={`contact-status ${
                            message.status === "Replied"
                              ? "replied"
                              : "unread"
                          }`}
                        >
                          {message.status || "Unread"}
                        </span>
                      </span>
                    </button>
                  ))}
                </section>

                <section className="contact-detail-panel">
                  {!selectedMessage ? (
                    <div className="contact-select-message">
                      <MailOpen aria-hidden="true" />
                      <h3>Select a message</h3>
                      <p>
                        Select a message from the list to view its
                        details and send a reply.
                      </p>
                    </div>
                  ) : (
                    <>
                      <div className="contact-detail-heading">
                        <div className="contact-sender-details">
                          <div className="contact-avatar">
                            {(selectedMessage.name || "?")
                              .charAt(0)
                              .toUpperCase()}
                          </div>

                          <div>
                            <strong>{selectedMessage.name}</strong>
                            <a href={`mailto:${selectedMessage.email}`}>
                              {selectedMessage.email}
                            </a>
                          <small>
                            <CalendarDays aria-hidden="true" />
                            {formatDate(selectedMessage.created_at)}
                          </small>
                          </div>
                      </div>
                      <span className={`contact-status ${selectedMessage.status === "Replied" ? "replied" : "unread"}`}>
                        {selectedMessage.status || "Unread"}
                      </span>
                      </div>

                      <div className="contact-original-message">
                        {selectedMessage.subject && <h3>{selectedMessage.subject}</h3>}
                        <p>{selectedMessage.message}</p>
                      </div>

                      {selectedMessage.admin_reply && (
                        <div className="contact-previous-reply">
                          <strong>Previous Admin Reply</strong>
                          <p>{selectedMessage.admin_reply}</p>

                          {selectedMessage.replied_at && (
                            <small>
                              Replied on:{" "}
                              {formatDate(selectedMessage.replied_at)}
                            </small>
                          )}
                          {emailStatusLabels[selectedMessage.email_status] && (
                            <div aria-live="polite">
                              <p>{emailStatusLabels[selectedMessage.email_status]}</p>
                              <p>Recorded attempts: {selectedMessage.email_attempt_count}</p>
                              {selectedMessage.last_email_attempt_at && (
                                <p>Last attempt: {formatDate(selectedMessage.last_email_attempt_at)}</p>
                              )}
                              {selectedMessage.smtp_accepted_at && (
                                <p>Accepted: {formatDate(selectedMessage.smtp_accepted_at)}</p>
                              )}
                              {selectedMessage.retry_available_at && (
                                <p>Next retry: {formatDate(selectedMessage.retry_available_at)}</p>
                              )}
                              {deliveryReasons[selectedMessage.reason] && (
                                <p>{deliveryReasons[selectedMessage.reason]}</p>
                              )}
                              {(selectedMessage.can_resend || selectedMessage.retry_available_at) && (
                                <button
                                  type="button"
                                  onClick={handleResendEmail}
                                  disabled={saving || !selectedMessage.can_resend}
                                >
                                  Resend Email
                                </button>
                              )}
                            </div>
                          )}
                        </div>
                      )}

                      <form
                        className="contact-reply-form"
                        onSubmit={handleReplySubmit}
                      >
                        <label htmlFor="admin-contact-reply">
                          {selectedMessage.admin_reply
                            ? "Update Reply"
                            : "Your Reply"}
                        </label>

                        <textarea
                          id="admin-contact-reply"
                          value={reply}
                          onChange={(event) =>
                            setReply(event.target.value)
                          }
                          placeholder="Type your reply here..."
                          rows={3}
                          maxLength={5000}
                          required
                          disabled={saving || selectedMessage.email_status === "sending"}
                        />

                        <div className="contact-reply-actions">
                          <small>{reply.length}/5000 characters</small>

                          <button
                            type="submit"
                            disabled={
                              saving || !reply.trim() ||
                              selectedMessage.email_status === "sending" ||
                              (draftRevision !== null && draftRevision !== selectedMessage.reply_revision)
                            }
                          >
                            <Send aria-hidden="true" />
                            {saving
                              ? "Sending..."
                              : selectedMessage.admin_reply
                              ? "Update Reply"
                              : "Send Reply"}
                          </button>
                        </div>
                      </form>
                    </>
                  )}
                </section>
              </div>
            )}
          </section>
        </div>
      </main>
    </div>
  );
}

export default AdminContact;
