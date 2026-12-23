# Generated endpoint inventory

See openapi.json for parameter locations and schemas. The auth and error guides apply to every operation. HTML excluded.

| Method | Path | Operation | Purpose |
|---|---|---|---|
| GET | `/healthz` | health_healthz_get | Health |
| GET | `/readyz` | ready_readyz_get | Ready |
| POST | `/v1/admissions` | admit_v1_admissions_post | Admit |
| GET | `/v1/admissions/{reservation_id}` | get_v1_admissions__reservation_id__get | Get |
| POST | `/v1/admissions/{reservation_id}/extend` | extend_v1_admissions__reservation_id__extend_post | Extend |
| POST | `/v1/admissions/{reservation_id}/topups` | top_up_v1_admissions__reservation_id__topups_post | Top Up |
| POST | `/v1/agent/conversations/{conversation}` | ask_v1_agent_conversations__conversation__post | Ask |
| GET | `/v1/agent/conversations/{conversation}` | history_v1_agent_conversations__conversation__get | History |
| POST | `/v1/agent/proposals` | propose_v1_agent_proposals_post | Propose |
| GET | `/v1/agent/proposals/{identifier}` | proposal_v1_agent_proposals__identifier__get | Proposal |
| POST | `/v1/agent/proposals/{identifier}/approve` | confirm_v1_agent_proposals__identifier__approve_post | Confirm |
| POST | `/v1/agent/proposals/{identifier}/reject` | reject_v1_agent_proposals__identifier__reject_post | Reject |
| DELETE | `/v1/agent/turns/{turn}` | cancel_v1_agent_turns__turn__delete | Cancel |
| PUT | `/v1/alerts/{identifier}` | update_alert_v1_alerts__identifier__put | Update Alert |
| POST | `/v1/analytics/dimensions` | dimensions_v1_analytics_dimensions_post | Dimensions |
| POST | `/v1/analytics/export` | export_v1_analytics_export_post | Export |
| POST | `/v1/analytics/overview` | overview_v1_analytics_overview_post | Overview |
| POST | `/v1/analytics/simulate` | simulate_v1_analytics_simulate_post | Simulate |
| POST | `/v1/analytics/spending` | spending_v1_analytics_spending_post | Spending |
| GET | `/v1/auth/challenge` | challenge_v1_auth_challenge_get | Challenge |
| POST | `/v1/auth/login` | login_v1_auth_login_post | Login |
| POST | `/v1/auth/logout` | logout_v1_auth_logout_post | Logout |
| GET | `/v1/auth/me` | me_v1_auth_me_get | Me |
| PUT | `/v1/auth/password` | password_v1_auth_password_put | Password |
| GET | `/v1/auth/sessions` | sessions_v1_auth_sessions_get | Sessions |
| DELETE | `/v1/auth/sessions/{identifier}` | revoke_v1_auth_sessions__identifier__delete | Revoke |
| PUT | `/v1/auth/users` | save_v1_auth_users_put | Save |
| GET | `/v1/auth/users` | users_v1_auth_users_get | Users |
| POST | `/v1/billing/imports` | billing_v1_billing_imports_post | Billing |
| PUT | `/v1/budgets/bulk` | bulk_v1_budgets_bulk_put | Bulk |
| GET | `/v1/capabilities` | capabilities_v1_capabilities_get | Capabilities |
| POST | `/v1/client-leases` | grant_client_lease_v1_client_leases_post | Grant Client Lease |
| POST | `/v1/client-leases/{lease_id}/renew` | renew_client_lease_v1_client_leases__lease_id__renew_post | Renew Client Lease |
| GET | `/v1/durability` | durability_v1_durability_get | Durability |
| GET | `/v1/events` | events_v1_events_get | Events |
| POST | `/v1/failure-policy` | failure_policy_v1_failure_policy_post | Failure Policy |
| POST | `/v1/ingest` | receive_v1_ingest_post | Receive |
| GET | `/v1/jobs/{identifier}` | status_v1_jobs__identifier__get | Status |
| POST | `/v1/manage/budgets/{node}` | create_v1_manage_budgets__node__post | Create |
| PUT | `/v1/manage/budgets/{node}` | update_v1_manage_budgets__node__put | Update |
| POST | `/v1/manage/budgets/{node}/archive` | archive_v1_manage_budgets__node__archive_post | Archive |
| PUT | `/v1/manage/budgets/{node}/failure-policy` | failure_policy_v1_manage_budgets__node__failure_policy_put | Failure Policy |
| GET | `/v1/manage/budgets/{node}/history` | budget_history_v1_manage_budgets__node__history_get | Budget History |
| PUT | `/v1/manage/budgets/{node}/name` | rename_node_v1_manage_budgets__node__name_put | Rename Node |
| PUT | `/v1/manage/budgets/{node}/window` | window_v1_manage_budgets__node__window_put | Window |
| POST | `/v1/manage/catalog/stage` | stage_v1_manage_catalog_stage_post | Stage |
| POST | `/v1/manage/catalog/{digest}/approve` | activate_v1_manage_catalog__digest__approve_post | Activate |
| POST | `/v1/manage/catalog/{digest}/reject` | reject_v1_manage_catalog__digest__reject_post | Reject |
| POST | `/v1/manage/credentials` | issue_v1_manage_credentials_post | Issue |
| POST | `/v1/manage/credentials/{key}/revoke` | disable_v1_manage_credentials__key__revoke_post | Disable |
| POST | `/v1/manage/customers/bulk` | bulk_customers_v1_manage_customers_bulk_post | Bulk Customers |
| PUT | `/v1/manage/customers/{customer}` | save_customer_v1_manage_customers__customer__put | Save Customer |
| GET | `/v1/manage/customers/{customer}` | customer_detail_v1_manage_customers__customer__get | Customer Detail |
| GET | `/v1/manage/customers/{customer}/usage` | customer_usage_v1_manage_customers__customer__usage_get | Customer Usage |
| PUT | `/v1/manage/organization` | rename_v1_manage_organization_put | Rename |
| PUT | `/v1/manage/plans/{plan}` | save_plan_v1_manage_plans__plan__put | Save Plan |
| POST | `/v1/manage/projects/{identifier}` | project_v1_manage_projects__identifier__post | Project |
| POST | `/v1/manage/reconciliation` | run_v1_manage_reconciliation_post | Run |
| POST | `/v1/manage/reconciliation/combined` | reconcile_accounts_v1_manage_reconciliation_combined_post | Reconcile Accounts |
| POST | `/v1/manage/reservations/{rid}/estimates` | record_estimate_v1_manage_reservations__rid__estimates_post | Record Estimate |
| POST | `/v1/manage/reservations/{rid}/recover` | recover_v1_manage_reservations__rid__recover_post | Recover |
| POST | `/v1/manage/reservations/{rid}/writeoff` | write_off_v1_manage_reservations__rid__writeoff_post | Write Off |
| PUT | `/v1/manage/settings/{target}` | settings_v1_manage_settings__target__put | Settings |
| GET | `/v1/manage/{resource}` | listing_v1_manage__resource__get | Listing |
| POST | `/v1/notifications/alerts/{identifier}/redrive` | redrive_alert_v1_notifications_alerts__identifier__redrive_post | Redrive Alert |
| PUT | `/v1/notifications/channels` | configure_channel_v1_notifications_channels_put | Configure Channel |
| GET | `/v1/notifications/channels` | list_channels_v1_notifications_channels_get | List Channels |
| GET | `/v1/notifications/deliveries` | notification_deliveries_v1_notifications_deliveries_get | Notification Deliveries |
| GET | `/v1/notifications/diagnostics` | notification_diagnostics_v1_notifications_diagnostics_get | Notification Diagnostics |
| POST | `/v1/pricing/sync` | pricing_v1_pricing_sync_post | Pricing |
| POST | `/v1/quotes` | quote_v1_quotes_post | Quote |
| GET | `/v1/records/{resource}` | records_v1_records__resource__get | Records |
| GET | `/v1/requests` | search_requests_v1_requests_get | Search Requests |
| GET | `/v1/requests/export` | export_requests_v1_requests_export_get | Export Requests |
| GET | `/v1/requests/{rid}` | details_v1_requests__rid__get | Details |
| GET | `/v1/search` | search_resources_v1_search_get | Search Resources |
| POST | `/v1/setup/administrator` | setup_administrator_v1_setup_administrator_post | Setup Administrator |
| GET | `/v1/views` | list_views_v1_views_get | List Views |
| PUT | `/v1/views/{identifier}` | put_view_v1_views__identifier__put | Put View |
| DELETE | `/v1/views/{identifier}` | remove_view_v1_views__identifier__delete | Remove View |
