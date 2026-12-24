+++
document_id = "COL"
topic = "collections"
title = "Collections policy"
version = 2
effective_from = 2026-07-01

# The same limits as the text, so code can check them. A test compares both.
[parameters.COL-1]
first_reminder_after_days = 10

[parameters.COL-2]
days_between_reminders = 10
max_reminders = 3

[parameters.COL-3]
overdue_more_than_days = 30
needs_formal_notice = true
+++

## COL-1 First payment reminder

Send the first payment reminder 10 calendar days after the due date. Before sending it, confirm that the payment records were synchronized with the ERP within the last 24 hours. If the synchronization is older than that, reconcile first and do not send the reminder.

## COL-2 Follow-up reminders

Send at most one follow-up reminder every 10 calendar days, up to three reminders for the same invoice.

## COL-3 Suspension review

An invoice that is more than 30 calendar days overdue may be referred for service suspension review, but only after a formal notice has been recorded under NTF-2. An analyst makes the referral; it is never automatic.