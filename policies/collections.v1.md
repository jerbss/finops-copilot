+++
document_id = "COL"
topic = "collections"
title = "Collections policy"
version = 1
effective_from = 2025-01-01
effective_to = 2026-06-30

# The same limits as the text, so code can check them. A test compares both.
[parameters.COL-1]
first_reminder_after_days = 5

[parameters.COL-2]
days_between_reminders = 7
max_reminders = 4

[parameters.COL-3]
overdue_more_than_days = 45
+++

## COL-1 First payment reminder

Send the first payment reminder 5 calendar days after the due date if the invoice still has an outstanding balance.

## COL-2 Follow-up reminders

Send at most one follow-up reminder every 7 calendar days, up to four reminders for the same invoice.

## COL-3 Suspension review

An invoice that is more than 45 calendar days overdue may be referred for service suspension review.