// GENERATED from docs/frontend/openapi.json by scripts/generate-openapi-bindings.mjs.
// Do not edit manually. These generated API bindings are intentionally isolated from the
// handwritten public SDK (financial semantics, lifecycle and provider integrations).
/* eslint-disable */
export const GENERATED_OPENAPI_CONTRACT_VERSION = "1";
export const PUBLIC_API_OPERATIONS = [
  {
    "operationId": "activate_v1_manage_catalog__digest__approve_post",
    "method": "POST",
    "path": "/v1/manage/catalog/{digest}/approve",
    "requestSchema": "#/components/schemas/Change",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "admit_v1_admissions_post",
    "method": "POST",
    "path": "/v1/admissions",
    "requestSchema": "#/components/schemas/AdmissionBody",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "archive_v1_manage_budgets__node__archive_post",
    "method": "POST",
    "path": "/v1/manage/budgets/{node}/archive",
    "requestSchema": "#/components/schemas/Change",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "budget_history_v1_manage_budgets__node__history_get",
    "method": "GET",
    "path": "/v1/manage/budgets/{node}/history",
    "requestSchema": null,
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "bulk_customers_v1_manage_customers_bulk_post",
    "method": "POST",
    "path": "/v1/manage/customers/bulk",
    "requestSchema": "#/components/schemas/BulkCustomers",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "create_v1_manage_budgets__node__post",
    "method": "POST",
    "path": "/v1/manage/budgets/{node}",
    "requestSchema": "#/components/schemas/Create",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "customer_detail_v1_manage_customers__customer__get",
    "method": "GET",
    "path": "/v1/manage/customers/{customer}",
    "requestSchema": null,
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "customer_usage_v1_manage_customers__customer__usage_get",
    "method": "GET",
    "path": "/v1/manage/customers/{customer}/usage",
    "requestSchema": null,
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "disable_v1_manage_credentials__key__revoke_post",
    "method": "POST",
    "path": "/v1/manage/credentials/{key}/revoke",
    "requestSchema": "#/components/schemas/Change",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "durability_v1_durability_get",
    "method": "GET",
    "path": "/v1/durability",
    "requestSchema": null,
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "extend_v1_admissions__reservation_id__extend_post",
    "method": "POST",
    "path": "/v1/admissions/{reservation_id}/extend",
    "requestSchema": "#/components/schemas/ExtendBody",
    "responseSchemas": {
      "200": "#/components/schemas/DecisionOut",
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "failure_policy_v1_manage_budgets__node__failure_policy_put",
    "method": "PUT",
    "path": "/v1/manage/budgets/{node}/failure-policy",
    "requestSchema": "#/components/schemas/NodePolicy",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "get_v1_admissions__reservation_id__get",
    "method": "GET",
    "path": "/v1/admissions/{reservation_id}",
    "requestSchema": null,
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "issue_v1_manage_credentials_post",
    "method": "POST",
    "path": "/v1/manage/credentials",
    "requestSchema": "#/components/schemas/Credential",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "listing_v1_manage__resource__get",
    "method": "GET",
    "path": "/v1/manage/{resource}",
    "requestSchema": null,
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "project_v1_manage_projects__identifier__post",
    "method": "POST",
    "path": "/v1/manage/projects/{identifier}",
    "requestSchema": "#/components/schemas/Project",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "quote_v1_quotes_post",
    "method": "POST",
    "path": "/v1/quotes",
    "requestSchema": "#/components/schemas/QuoteBody",
    "responseSchemas": {
      "200": "#/components/schemas/QuoteOut",
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "receive_v1_ingest_post",
    "method": "POST",
    "path": "/v1/ingest",
    "requestSchema": null,
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "reconcile_accounts_v1_manage_reconciliation_combined_post",
    "method": "POST",
    "path": "/v1/manage/reconciliation/combined",
    "requestSchema": "#/components/schemas/Combined",
    "responseSchemas": {
      "200": "#/components/schemas/Reconciliation",
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "record_estimate_v1_manage_reservations__rid__estimates_post",
    "method": "POST",
    "path": "/v1/manage/reservations/{rid}/estimates",
    "requestSchema": "#/components/schemas/Estimate-Input",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "recover_v1_manage_reservations__rid__recover_post",
    "method": "POST",
    "path": "/v1/manage/reservations/{rid}/recover",
    "requestSchema": "#/components/schemas/Recovery",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "reject_v1_manage_catalog__digest__reject_post",
    "method": "POST",
    "path": "/v1/manage/catalog/{digest}/reject",
    "requestSchema": "#/components/schemas/Change",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "rename_node_v1_manage_budgets__node__name_put",
    "method": "PUT",
    "path": "/v1/manage/budgets/{node}/name",
    "requestSchema": "#/components/schemas/Rename",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "rename_v1_manage_organization_put",
    "method": "PUT",
    "path": "/v1/manage/organization",
    "requestSchema": "#/components/schemas/Organization",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "run_v1_manage_reconciliation_post",
    "method": "POST",
    "path": "/v1/manage/reconciliation",
    "requestSchema": "#/components/schemas/Invoice",
    "responseSchemas": {
      "200": "#/components/schemas/Reconciliation",
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "save_customer_v1_manage_customers__customer__put",
    "method": "PUT",
    "path": "/v1/manage/customers/{customer}",
    "requestSchema": "#/components/schemas/CustomerChange",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "save_plan_v1_manage_plans__plan__put",
    "method": "PUT",
    "path": "/v1/manage/plans/{plan}",
    "requestSchema": "#/components/schemas/Plan",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "settings_v1_manage_settings__target__put",
    "method": "PUT",
    "path": "/v1/manage/settings/{target}",
    "requestSchema": null,
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "stage_v1_manage_catalog_stage_post",
    "method": "POST",
    "path": "/v1/manage/catalog/stage",
    "requestSchema": "#/components/schemas/Snapshot",
    "responseSchemas": {
      "200": "#/components/schemas/Candidate",
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "top_up_v1_admissions__reservation_id__topups_post",
    "method": "POST",
    "path": "/v1/admissions/{reservation_id}/topups",
    "requestSchema": "#/components/schemas/TopUpBody",
    "responseSchemas": {
      "200": "#/components/schemas/DecisionOut",
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "update_v1_manage_budgets__node__put",
    "method": "PUT",
    "path": "/v1/manage/budgets/{node}",
    "requestSchema": "#/components/schemas/Budget",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "window_v1_manage_budgets__node__window_put",
    "method": "PUT",
    "path": "/v1/manage/budgets/{node}/window",
    "requestSchema": "#/components/schemas/Window",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  },
  {
    "operationId": "write_off_v1_manage_reservations__rid__writeoff_post",
    "method": "POST",
    "path": "/v1/manage/reservations/{rid}/writeoff",
    "requestSchema": "#/components/schemas/WriteOff",
    "responseSchemas": {
      "200": null,
      "422": "#/components/schemas/HTTPValidationError"
    }
  }
] as const;
export const OPENAPI_SCHEMA_NAMES = [
  "Account",
  "Action",
  "AdmissionBody",
  "Attempt",
  "Body_approve_dashboard__org__approve__identifier__post",
  "Body_ask_dashboard__org__ask_post",
  "Body_enter_dashboard_post",
  "Body_logout_dashboard__org__logout_post",
  "Body_preview_dashboard__org__preview_post",
  "BoundQuality",
  "BrowserSession",
  "Budget",
  "BulkCustomers",
  "Candidate",
  "Capabilities",
  "Capability",
  "Capacity",
  "Change",
  "Channel",
  "Combined",
  "Cost",
  "Create",
  "Credential",
  "CustomerChange",
  "CustomerSeed",
  "Decision",
  "DecisionOut",
  "Destination",
  "Detail",
  "EscrowSettings",
  "Estimate-Input",
  "Estimate-Output",
  "ExtendBody",
  "FailurePolicy",
  "FailureRule",
  "HTTPValidationError",
  "Identity",
  "Invoice",
  "Job",
  "Journal",
  "Kind",
  "LeaseBody",
  "LeaseOut",
  "LeaseTerms",
  "Level",
  "Line",
  "Login",
  "MeasuredDecisionOut",
  "Member",
  "NodePolicy",
  "Organization",
  "Overrides",
  "Overview",
  "Page",
  "Password",
  "Period",
  "Plan",
  "Point",
  "Policy",
  "PolicyBody",
  "PolicyOut",
  "Posting",
  "Project",
  "Proposal",
  "Pull",
  "Question",
  "QuoteBody",
  "QuoteOut",
  "RatesOut",
  "Reconciliation",
  "Recovery",
  "Redrive",
  "Rename",
  "RenewBody",
  "Report",
  "Reservation",
  "SavedView",
  "SavedViewInput",
  "Scenario",
  "Scope",
  "SearchResult",
  "Setup",
  "Snapshot",
  "State",
  "TopUpBody",
  "Totals",
  "Transition",
  "Turn",
  "User",
  "ValidationError",
  "Window",
  "WriteOff"
] as const;
export type PublicOperationId = (typeof PUBLIC_API_OPERATIONS)[number]['operationId'];
