# Run demos and tests without sending email

FortiSOAR emails a record's new owner through **Delivery Rules** (Settings > Delivery Rules). The
rules `Alert - Notify Updates` and `Case - Notify Updates` send one mail per reassigned record, so a
script that reassigns 80 records sends 80 mails. Each rule has two columns, *In-App Notifications*
(the bell) and *Email Notification*; pyfsr switches them from `client.rules`.

```python
rules = client.rules
for r in rules.email_rules():            # which rules email, and on which event
    print(r["name"], r["entity_type"], r["event_type"], r["email"], r["in_app"])

rules.assert_no_email_on_assignment()    # raises while an active rule mails the assignee

with rules.quiet_notifications():        # emails off, bell on; restored on exit, even on error
    reassign_many_records()
```

`quiet_notifications()` leaves approval and manual-input rules alone and puts back the state it found,
so a baseline you set on purpose stays. For a standing change use `snap = rules.use_in_app_only([...names...])`
and `rules.restore_delivery_rules(snap)`. On the command line: `pyfsr notifications email-rules`,
`pyfsr notifications quiet --rule "Alert - Notify Updates"`, `pyfsr notifications restore FILE`.

Not every email can be switched off this way: comment mentions mail the mentioned user, and the
calling user's own preferences (`client.notifications.preferences()` / `set_preferences(email=False)`)
can only be changed by that user. A delivery rule can also be narrowed instead of muted: its
`trigger_condition` takes the same filters as a grid (for example `severity` is High or Critical, set with
`rules.update_delivery_rule(name, trigger_condition=...)`). A rule has no batching, digest or rate limit.
