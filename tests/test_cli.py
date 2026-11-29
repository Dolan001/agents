import hashlib
import json
import re
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from PIL import Image

from ai_workflow.capabilities import detect_prd_capabilities
from ai_workflow.cli import (
    _backend_prerequisite_fingerprint,
    _frontend_prerequisite_fingerprint,
    _require_frontend_baseline,
    main,
)
from ai_workflow.commands import run_command_groups
from ai_workflow.deployment import _load_local_aws_environment
from ai_workflow.design import (
    _source_checks_passed,
    approve_generated_html,
    classify_design_inputs,
    validate_html_approval,
)
from ai_workflow.design_fidelity import (
    approved_baseline,
    validate_design_fidelity_comparison,
    validate_design_fidelity_evidence,
)
from ai_workflow.discovery import detect
from ai_workflow.documents import DOCUMENTS, _next_build_command, validate_document_set
from ai_workflow.execution import (
    _artifact_ok,
    _build_context_bundle,
    _complete_task_contract,
    _feature_input_files,
    _node_input_files,
    _run_scoped_dependency_repair,
    _scope_repair_request,
    _validate_project_test_commands,
)
from ai_workflow.frameworks import detect_prd_frameworks, resolve_frameworks
from ai_workflow.git import run_git
from ai_workflow.issues import issue_summary, track_build_issue
from ai_workflow.model import PHASES, StateStore
from ai_workflow.pipeline import node_cache_key, ready_phases, validate_control_plane
from ai_workflow.prd import (
    architecture_decisions,
    sanitize_text,
    validate_decision_sources,
    validate_prd,
)
from ai_workflow.progress import progress_snapshot
from ai_workflow.requirements import parse_prd
from ai_workflow.structure import (
    validate_backend_evidence,
    validate_client_integration_evidence,
    validate_database_evidence,
    validate_rag_evidence,
    validate_realtime_evidence,
    validate_structure,
    validate_webscraping_evidence,
)
from ai_workflow.tokens import parse_token
from ai_workflow.visual_diff import compare_pixels


@pytest.fixture(autouse=True)
def _stub_local_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI unit agents produce evidence, not runnable web containers."""
    backend = {"url": "http://127.0.0.1:8000", "port": 8000}
    monkeypatch.setattr("ai_workflow.execution.start_backend_preview", lambda project: backend)
    monkeypatch.setattr("ai_workflow.cli.start_backend_preview", lambda project: backend)
    monkeypatch.setattr(
        "ai_workflow.cli.start_local_preview",
        lambda project, framework: {"url": "http://127.0.0.1:5173"},
    )


@pytest.mark.parametrize(
    ("declarations", "expected"),
    [
        ("Backend framework: FastAPI\nFrontend framework: React", "start-backend"),
        ("Frontend framework: React", "start-design"),
        ("Desktop framework: Python Desktop", "start-desktop"),
    ],
)
def test_document_next_command_follows_first_selected_phase(
    tmp_path: Path, declarations: str, expected: str
) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text(declarations)
    assert _next_build_command(tmp_path, prd) == f"${expected} --prd PRD.md"


def test_detects_explicit_and_requirement_backed_rag(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text("# Product\n\n- RAG: Required\n- Provide document question answering.\n")
    assert detect_prd_capabilities(prd) == {"rag": True, "webscraping": False}

    prd.write_text("# Product\n\n- RAG: Not required\n")
    assert detect_prd_capabilities(prd) == {"rag": False, "webscraping": False}

    prd.write_text("# Product\n\n- Add semantic search over approved documents.\n")
    assert detect_prd_capabilities(prd) == {"rag": True, "webscraping": False}

    prd.write_text("# Product\n\n- Let customers chat with uploaded documents.\n")
    assert detect_prd_capabilities(prd) == {"rag": True, "webscraping": False}


def test_rejects_conflicting_rag_declaration(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text("- RAG: Not required\n- Users need a knowledge-base assistant.\n")
    with pytest.raises(RuntimeError, match="declares RAG not required"):
        detect_prd_capabilities(prd)


def test_detects_explicit_and_requirement_backed_webscraping(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text(
        "# Product\n\n- RAG: Not required\n- Web scraping: Required\n"
        "- Scrape https://tickets.example.com for match availability.\n"
    )
    assert detect_prd_capabilities(prd) == {"rag": False, "webscraping": True}

    prd.write_text("# Product\n\n- RAG: Not required\n- Web scraping: Not required\n")
    assert detect_prd_capabilities(prd) == {"rag": False, "webscraping": False}

    prd.write_text(
        "# Product\n\n- Extract data from a website and monitor the website for changes.\n"
    )
    assert detect_prd_capabilities(prd) == {"rag": False, "webscraping": True}


def test_rejects_conflicting_webscraping_declaration(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text(
        "- Web scraping: Not required\n"
        "- Scrape https://tickets.example.com for match availability.\n"
    )
    with pytest.raises(RuntimeError, match="declares web scraping not required"):
        detect_prd_capabilities(prd)


def test_rag_evidence_is_phase_specific_and_fail_closed(tmp_path: Path) -> None:
    evidence = tmp_path / ".ai" / "evidence" / "rag"
    evidence.mkdir(parents=True)
    payload = {
        "version": 1,
        "capability": "rag",
        "phase": "integration",
        "dataset_version": "eval-v1",
        "checks": {
            "typed_api_contract": True,
            "authorization_before_retrieval": True,
            "tenant_isolation": True,
            "grounded_abstention": True,
            "citation_span_validation": True,
            "stream_recovery": True,
            "source_authorization": True,
        },
        "metrics": [
            {
                "name": "citation_precision",
                "value": 1.0,
                "threshold": 1.0,
                "comparison": ">=",
                "passed": True,
            }
        ],
        "commands": [{"argv": ["pytest", "tests/integration"], "cwd": ".", "exit_code": 0}],
        "verified": True,
    }
    (evidence / "integration.json").write_text(json.dumps(payload))
    schema = Path(__file__).resolve().parents[1] / "schemas" / "rag-verification.schema.json"
    assert validate_rag_evidence(tmp_path, schema, "integration")["verified"] is True

    payload["checks"].pop("tenant_isolation")
    (evidence / "integration.json").write_text(json.dumps(payload))
    with pytest.raises(RuntimeError, match="RAG verification evidence is invalid"):
        validate_rag_evidence(tmp_path, schema, "integration")

    payload["checks"]["tenant_isolation"] = True
    payload["metrics"][0]["value"] = 0.5
    (evidence / "integration.json").write_text(json.dumps(payload))
    with pytest.raises(RuntimeError, match="does not satisfy its threshold"):
        validate_rag_evidence(tmp_path, schema, "integration")


def test_backend_rag_evidence_accepts_cross_tenant_leakage_metric(tmp_path: Path) -> None:
    evidence = tmp_path / ".ai" / "evidence" / "rag"
    evidence.mkdir(parents=True)
    names = [
        "recall_at_8",
        "cross_tenant_leakage",
        "grounded_claim_precision",
        "citation_validity",
        "abstention_accuracy",
        "retrieval_p95_ms",
        "external_provider_cost",
    ]
    payload = {
        "version": 1,
        "capability": "rag",
        "phase": "backend",
        "dataset_version": "eval-v1",
        "checks": {
            "typed_api_contract": True,
            "authorization_before_retrieval": True,
            "tenant_isolation": True,
            "grounded_abstention": True,
            "citation_span_validation": True,
            "stream_recovery": True,
            "source_authorization": True,
            "source_lifecycle": True,
            "idempotent_ingestion": True,
            "embedding_version_isolation": True,
            "hybrid_retrieval": True,
            "exact_recall_baseline": True,
            "context_budget": True,
            "prompt_injection_resistance": True,
            "provider_failure_bounds": True,
            "deletion_and_reindex": True,
            "usage_accounting": True,
        },
        "metrics": [
            {"name": name, "value": 1.0, "threshold": 1.0, "comparison": "==", "passed": True}
            for name in names
        ],
        "commands": [{"argv": ["pytest", "tests/rag"], "cwd": ".", "exit_code": 0}],
        "verified": True,
    }
    (evidence / "backend.json").write_text(json.dumps(payload))
    schema = Path(__file__).resolve().parents[1] / "schemas" / "rag-verification.schema.json"
    assert validate_rag_evidence(tmp_path, schema, "backend")["verified"] is True


def test_webscraping_evidence_requires_exact_stable_results(tmp_path: Path) -> None:
    evidence = tmp_path / ".ai" / "evidence" / "webscraping"
    evidence.mkdir(parents=True)
    payload = {
        "version": "1.0.0",
        "capability": "webscraping",
        "phase": "backend",
        "backend": "fastapi",
        "fixture_first": True,
        "sites": [
            {
                "site": "example-tickets",
                "registry_version": "v1",
                "fixture_ids": ["match-list-v1"],
                "required_field_accuracy": 1.0,
                "required_field_completeness": 1.0,
                "selector_trials_passed": 6,
                "selector_trials_total": 6,
                "nested_contexts_tested": True,
                "fallbacks_tested": True,
            }
        ],
        "checks": {
            "idempotency": True,
            "no_change_success": True,
            "error_taxonomy": True,
            "bounded_execution": True,
            "browser_cleanup": True,
            "secret_scan": True,
            "evidence_retention": True,
        },
        "live_scope": {"enabled": False, "approved_domains": [], "page_limit": 0},
        "unresolved_critical": [],
        "verified": True,
        "checked_at": "2026-09-04T10:00:00+00:00",
    }
    (evidence / "backend.json").write_text(json.dumps(payload))
    schema = (
        Path(__file__).resolve().parents[1] / "schemas" / "webscraping-verification.schema.json"
    )
    assert validate_webscraping_evidence(tmp_path, schema, "backend")["verified"] is True

    payload["sites"][0]["required_field_accuracy"] = 0.99
    (evidence / "backend.json").write_text(json.dumps(payload))
    with pytest.raises(RuntimeError, match="required fields are not exact"):
        validate_webscraping_evidence(tmp_path, schema, "backend")


def _valid_generated_prd(
    frontend: str = "react",
    backend: str = "fastapi",
    aws: bool = False,
    mobile: bool = False,
) -> str:
    frontend_name = "React" if frontend == "react" else "Next.js"
    backend_name = "FastAPI" if backend == "fastapi" else "Django REST Framework"
    directives = f"Frontend framework: {frontend_name}\nBackend framework: {backend_name}"
    if mobile:
        directives += "\nMobile framework: Flutter"
    if aws:
        directives += "\nDeployment provider: AWS"
    decisions = [
        "Repository layout: Standard application monorepo",
        (
            f"Applications: {frontend_name} web, Flutter mobile, and {backend_name} backend"
            if mobile
            else f"Applications: {frontend_name} web and {backend_name} backend"
        ),
        "Database engine: PostgreSQL",
        "API base path: /api/v1",
        "API contract: OpenAPI with generated typed client",
        "Authentication transport: Secure HTTP-only cookie session with CSRF protection",
        "Authorization model: Customer role with object ownership enforcement",
        "Background jobs: Not required",
        "Scheduled jobs: Not required",
        "Realtime: Not required",
        "RAG: Not required",
        "Web scraping: Not required",
        "File uploads: Not required",
        "Object storage: Not required",
        "External integrations: None",
        "Multi-tenancy: Not required",
        "Audit logging: Required",
        "Localization: Not required",
        (
            "Data retention and deletion: Delete customer data on approved account closure and "
            "retain audit events for 90 days"
        ),
        (
            "Backend delivery: FastAPI domain services"
            if backend == "fastapi"
            else "Backend delivery: Django REST Framework domain services"
        ),
        (
            "Database migrations: Alembic migrations; additive by default"
            if backend == "fastapi"
            else "Database migrations: Django migrations; additive by default"
        ),
        (
            "Backend boundaries: Models, services, repositories, queries, schemas, dependencies, "
            "and routes"
            if backend == "fastapi"
            else (
                "Backend boundaries: Models, services, selectors, serializers, permissions, views, "
                "and URLs"
            )
        ),
        "Query policy: Constraint/index design plus measured query-count or plan budgets",
        (
            "API error contract: Stable validation, authentication, authorization, not-found, "
            "conflict, throttling, and server errors"
        ),
        "Pagination policy: Cursor pagination for account activity",
        "Background execution: Not applicable",
        "Schedule execution: Not applicable",
        "Realtime transport: Not applicable",
    ]
    if backend == "fastapi":
        decisions.append("Database execution model: Async for concurrent API I/O")
    else:
        decisions.append("User model strategy: Custom user model before first migration")
    decisions.extend(
        [
            (
                "Web delivery: React single-page application"
                if frontend == "react"
                else "Web delivery: Next.js App Router application"
            ),
            (
                "Rendering strategy: Browser-rendered routes with explicit route boundaries"
                if frontend == "react"
                else (
                    "Rendering strategy: Server Components by default with minimal Client "
                    "Component boundaries"
                )
            ),
            "Client API boundary: Generated typed client with runtime response validation",
            (
                "Client state coverage: Loading, empty, success, validation, unauthorized, "
                "forbidden, timeout/offline, error, and retry"
            ),
            "Accessibility target: WCAG 2.2 AA",
            "Responsive targets: Mobile, tablet, desktop, zoom, long-content, and overflow",
            "SEO and metadata: Required",
            "Offline behavior: Not required",
        ]
    )
    if frontend == "nextjs":
        decisions.append(
            "Caching strategy: Dynamic account data uses no-store; public help content "
            "revalidates hourly"
        )
    if mobile:
        decisions.extend(
            [
                "Mobile delivery: Flutter application for Android and iOS",
                (
                    "Mobile architecture: Feature-first presentation, application, domain, and "
                    "data boundaries"
                ),
                "Mobile API boundary: Generated typed client with runtime response validation",
                (
                    "Mobile state coverage: Loading, empty, success, validation, unauthorized, "
                    "forbidden, offline, error, and retry"
                ),
                "Mobile offline behavior: Not required",
                "Mobile platform integrations: Secure storage and deep links",
                (
                    "Mobile accessibility target: Screen reader, text scaling, contrast, focus, "
                    "and reduced-motion support"
                ),
                (
                    "Mobile release targets: Android 10 and iOS 16 minimums, release signing "
                    "owned by Mobile, official stores, and staged rollout"
                ),
            ]
        )
    if aws:
        topology = (
            "CloudFront, WAF, ALB, ECS, ECR, RDS PostgreSQL, Route 53, ACM, KMS, "
            "CloudWatch, and AWS Backup"
        )
        if frontend == "react":
            topology += ", with private S3 for static output"
        decisions.extend(
            [
                "AWS region: ap-southeast-1",
                "AWS environment isolation: Separate development, staging, and production accounts",
                "Production domain: app.example.com owned in Route 53",
                "Availability target: 99.9% monthly availability",
                "Recovery point objective: 15 minutes",
                "Recovery time objective: 60 minutes",
                (
                    "Traffic and scaling assumptions: 1000 daily users, 50 requests per second "
                    "peak, and 20% annual growth"
                ),
                "Monthly cost budget: USD 500 approved maximum",
                "Data residency: Singapore region only",
                "Backup retention: 35 days with quarterly restore tests",
                "Deployment approval owner: Release manager",
                f"AWS runtime topology: {topology}",
                (
                    "AWS identity: GitHub OIDC for CI/CD; IAM roles for workloads; Secrets Manager "
                    "for runtime secrets"
                ),
            ]
        )
    sections = {
        "Document Status": "Status: READY",
        "Build Directives": directives,
        "Architecture and Capability Decisions": "\n".join(
            f"- {decision}" for decision in decisions
        ),
        "Product Summary": "A customer account system for registered customers.",
        "Goals and Non-Goals": "Goal: provide account access.\nNon-goal: public social profiles.",
        "Users, Roles, and Permissions": "Customer: may view only their own account.",
        "User Journeys": "A customer signs in and views their account.",
        "Functional Requirements": "- FR-001: An authenticated customer can view their account.",
        "Acceptance Criteria": (
            "- AC-001 (FR-001): Given an authenticated customer, when the account is requested, "
            "then only that customer's account is returned; invalid and unauthorized requests use "
            "the documented error contract."
        ),
        "Business Rules and Edge Cases": "- BR-001: Account ownership cannot be transferred.",
        "Data Entities and Relationships": "Account belongs to exactly one customer.",
        "APIs and Integrations": (
            "A versioned account API returns typed success and error responses."
        ),
        "Client Experience": "The account view has loading, empty, error, and success states.",
        "Authentication and Authorization": (
            "Session authentication and owner authorization are required."
        ),
        "Background Jobs and Realtime": "Not required.",
        "Security, Privacy, and Compliance": "Protect account data and audit denied access.",
        "Non-Functional Requirements": (
            "- NFR-001: The account API responds within 300 ms at p95 under expected peak traffic."
        ),
        "Observability and Audit": "Record request outcomes without sensitive payloads.",
        "Deployment and Environments": (
            "Promote one immutable digest through staging. Production approval protects compatible "
            "singleton migration execution, health checks, alarms, rollback, backup, and restore."
            if aws
            else "Local, test, staging, and production configuration stay separate."
        ),
        "Credential Inventory": (
            "| Service | Variable | Environments | Secret destination | Owner |\n"
            "|---|---|---|---|---|\n"
            "| Database | DATABASE_URL | Local and runtime | "
            "ignored env file or secret manager | Backend |"
            + (
                "\n| AWS | AWS_ACCESS_KEY_ID | Local deployment | ignored env file | Platform |"
                "\n| AWS | AWS_SECRET_ACCESS_KEY | Local deployment | ignored env file | Platform |"
                "\n| AWS | AWS_REGION | All deployment environments | configuration | Platform |"
                if aws
                else ""
            )
        ),
        "Testing and Release Gates": (
            "API, authorization, integration, browser, and security checks must pass."
        ),
        "Assumptions, Dependencies, and Risks": (
            "Assumption: customers already have verified accounts."
        ),
        "Open Questions": "None.",
        "Traceability": (
            "| Requirement | Acceptance | Interface | Data | Tests |\n"
            "|---|---|---|---|---|\n"
            "| FR-001, NFR-001 | AC-001 | Account view and API | Account | "
            "API, authorization, performance, browser |"
        ),
    }
    body = "\n\n".join(f"## {heading}\n\n{content}" for heading, content in sections.items())
    return f"# Product Requirements Document\n\n{body}\n"


def _generated_decision_sources(prd: str) -> dict[str, str]:
    decisions, errors = architecture_decisions(prd)
    assert errors == []
    return {key: "requirements" for key in decisions}


def _valid_python_package_prd(mode: str = "CLI", gui: bool = False) -> str:
    template = _valid_generated_prd()
    parts = re.split(r"(?m)^## (.+)\n\n", template)
    sections = dict(zip(parts[1::2], parts[2::2], strict=True))
    directives = f"Python package: {mode}"
    applications = f"Python {mode} package"
    if gui:
        directives += "\nDesktop framework: Python Desktop"
        applications += " and PySide6 desktop GUI"
    sections["Build Directives"] = directives + "\n\n"
    decisions = [
        "Repository layout: Standard application monorepo",
        f"Applications: {applications}",
        "Background jobs: Not required",
        "Scheduled jobs: Not required",
        "Realtime: Not required",
        "RAG: Not required",
        "Web scraping: Not required",
        "File uploads: Not required",
        "Object storage: Not required",
        "External integrations: None",
        "Multi-tenancy: Not required",
        "Audit logging: Not required",
        "Localization: Not required",
        "Data retention and deletion: Local files are retained until the user deletes them",
    ]
    sections["Architecture and Capability Decisions"] = (
        "\n".join(f"- {item}" for item in decisions) + "\n\n"
    )
    sections["Product Summary"] = "Reusable local conversion tool.\n\n"
    sections["Goals and Non-Goals"] = "Convert local text; no network service.\n\n"
    sections["Users, Roles, and Permissions"] = "Local users run their own tool.\n\n"
    sections["User Journeys"] = "Install the package, then convert local input.\n\n"
    sections["Functional Requirements"] = "- FR-001: Convert local text on request.\n\n"
    sections["Acceptance Criteria"] = (
        "- AC-001 (FR-001): Given installed tools, when the user converts valid text, "
        "then the result is returned.\n\n"
    )
    sections["Business Rules and Edge Cases"] = "- BR-001: Empty input is rejected.\n\n"
    sections["Data Entities and Relationships"] = "Only local input and output exist.\n\n"
    sections["APIs and Integrations"] = "No network API or integration is required.\n\n"
    sections["Client Experience"] = "The package reports actionable errors.\n\n"
    sections["Authentication and Authorization"] = "No account or authentication is required.\n\n"
    sections["Security, Privacy, and Compliance"] = "Input stays on the device.\n\n"
    sections["Non-Functional Requirements"] = "- NFR-001: Convert input within 2 seconds.\n\n"
    sections["Observability and Audit"] = "Errors go to standard error without input.\n\n"
    sections["Deployment and Environments"] = (
        "Install a wheel locally; cloud deployment is deferred.\n\n"
    )
    sections["Credential Inventory"] = "No credentials are required.\n\n"
    sections["Testing and Release Gates"] = (
        "Build wheel and sdist and test isolated installation.\n\n"
    )
    sections["Assumptions, Dependencies, and Risks"] = "Python is installed locally.\n\n"
    sections["Traceability"] = "FR-001, NFR-001 -> AC-001 -> package installation tests.\n"
    return "# Product Requirements Document\n\n" + "\n\n".join(
        f"## {heading}\n\n{content.strip()}" for heading, content in sections.items()
    ) + "\n"


def _valid_supplemental_document(name: str) -> str:
    title, headings = DOCUMENTS[name]
    coverage = (
        "Source: PRD.md. Covers FR-001, BR-001, and NFR-001. The React client uses loading, "
        "empty, success, validation, unauthorized, forbidden, error, and retry states across "
        "mobile, tablet, desktop, and 200% zoom with WCAG 2.2 AA behavior. The FastAPI backend "
        "uses PostgreSQL, Alembic migration controls, constraints, indexes, service transactions, "
        "authorization, query optimization, measured queries, OpenAPI, and /api/v1. The monorepo "
        "records security and observability. Deployment is not requested and remains deferred."
    )
    sections = []
    for heading in headings:
        content = "Status: READY" if heading == "Document Status" else coverage
        sections.append(f"## {heading}\n\n{content}")
    return f"# {title}\n\n" + "\n\n".join(sections) + "\n"


def _valid_python_supplemental_document(name: str) -> str:
    title, headings = DOCUMENTS[name]
    coverage = (
        "Source: PRD.md. FR-001, BR-001, NFR-001. Python CLI package install and error "
        "behavior are specified. The monorepo records security and observability. "
        "A backend is not required and is deferred. Cloud deployment is deferred."
    )
    sections = [
        f"## {heading}\n\n{'Status: READY' if heading == 'Document Status' else coverage}"
        for heading in headings
    ]
    return f"# {title}\n\n" + "\n\n".join(sections) + "\n"


def test_phase_and_feature_contexts_retain_required_project_documents(tmp_path: Path) -> None:
    for name in DOCUMENTS:
        (tmp_path / name).write_text(f"# {name}\n\nACC-001 contract.\n")
    (tmp_path / "PRD.md").write_text("# PRD\n\nACC-001 " + "product outcome " * 6000)
    (tmp_path / "docs/generated").mkdir(parents=True)
    (tmp_path / "docs/generated/requirements.json").write_text(
        json.dumps({"requirements": [{"requirement_id": "ACC-001"}]})
    )
    (tmp_path / "docs/api").mkdir()
    (tmp_path / "docs/api/contract-plan.json").write_text(
        json.dumps({"requirement_id": "ACC-001", "path": "/api/v1/accounts"})
    )
    (tmp_path / ".ai/discovery").mkdir(parents=True)
    (tmp_path / ".ai/discovery/repository-map.json").write_text("{}")

    expectations = {
        "requirements": {"PRD.md", "TRD.md", "BACKEND_SPEC.md"},
        "design": {
            "PRD.md",
            "TRD.md",
            "UI_UX_SPEC.md",
            "docs/generated/requirements.json",
            "docs/api/contract-plan.json",
        },
        "frontend": {
            "PRD.md",
            "TRD.md",
            "UI_UX_SPEC.md",
            "docs/generated/requirements.json",
            "docs/api/contract-plan.json",
        },
        "mobile": {
            "PRD.md",
            "TRD.md",
            "UI_UX_SPEC.md",
            "docs/generated/requirements.json",
            "docs/api/contract-plan.json",
        },
        "backend": {
            "PRD.md",
            "TRD.md",
            "BACKEND_SPEC.md",
            "docs/generated/requirements.json",
            "docs/api/contract-plan.json",
        },
        "integration": {
            "PRD.md",
            "TRD.md",
            "UI_UX_SPEC.md",
            "BACKEND_SPEC.md",
            "docs/generated/requirements.json",
            "docs/api/contract-plan.json",
        },
        "testing": {
            "PRD.md",
            "TRD.md",
            "UI_UX_SPEC.md",
            "BACKEND_SPEC.md",
            "DELIVERY_SPEC.md",
            "docs/generated/requirements.json",
            "docs/api/contract-plan.json",
        },
        "deployment": {
            "PRD.md",
            "TRD.md",
            "BACKEND_SPEC.md",
            "DELIVERY_SPEC.md",
            "docs/generated/requirements.json",
            "docs/api/contract-plan.json",
        },
        "delivery": {
            "PRD.md",
            "TRD.md",
            "UI_UX_SPEC.md",
            "BACKEND_SPEC.md",
            "DELIVERY_SPEC.md",
            "docs/generated/requirements.json",
            "docs/api/contract-plan.json",
        },
    }
    feature = {
        "feature_id": "accounts",
        "requirement_ids": ["ACC-001"],
        "inputs": ["docs/api/contract-plan.json"],
        "allowed_paths": ["apps/**", "tests/**"],
    }
    fanout_phases = {"frontend", "mobile", "backend", "integration", "testing"}
    for phase, expected in expectations.items():
        phase_inputs = set(_node_input_files(tmp_path, phase, "test-node"))
        assert expected <= phase_inputs
        if phase in fanout_phases:
            feature_inputs = set(_node_input_files(tmp_path, phase, "test-node", feature))
            assert expected <= feature_inputs

    design_inputs = _node_input_files(tmp_path, "design", "create-design-specification")
    bundle_path = _build_context_bundle(
        tmp_path,
        "design/create-design-specification/phase",
        "design",
        design_inputs,
        {"assumptions": ["PRD source: PRD.md"]},
        None,
        None,
    )
    bundle = json.loads(bundle_path.read_text())
    required = {item["path"] for item in bundle["required_reference_files"]}
    assert expectations["design"] <= required
    assert "PRD.md" in bundle["omitted_paths"]


def test_prd_validator_accepts_complete_webscraping_contract(tmp_path: Path) -> None:
    content = _valid_generated_prd()
    content = content.replace("Background jobs: Not required", "Background jobs: Required")
    content = content.replace("Web scraping: Not required", "Web scraping: Required")
    content = content.replace(
        "Background execution: Not applicable",
        "Background execution: Celery with Redis and transactional outbox",
    )
    scraping_decisions = "\n".join(
        [
            (
                "- Scraping websites: Example Tickets https://tickets.example.com with allowed "
                "path scope /matches/** and prohibited account paths"
            ),
            (
                "- Scraping targets: Match record fields title, date, price and availability "
                "with required types and validation"
            ),
            (
                "- Scraping access policy: Product owner authorized access; stop on CAPTCHA, "
                "queue, denial or block"
            ),
            "- Scraping authentication: Not required for approved public match pages",
            (
                "- Scraping source strategy: Static HTTP first; canonical UC browser only for "
                "JavaScript-rendered pages"
            ),
            (
                "- Scraping navigation: URL match pages with pagination, nested iframe checks, "
                "open shadow checks and state waits"
            ),
            (
                "- Scraping selector registry: Versioned YAML with primary selector, fallbacks, "
                "validation, fingerprint and rollback"
            ),
            (
                "- Scraping execution: On-demand and hourly schedule with domain rate and "
                "concurrency limits, timeout, cancellation and bounded retry"
            ),
            (
                "- Scraping persistence: PostgreSQL natural keys and idempotent updates with "
                "duplicate history and success-with-no-change"
            ),
            (
                "- Scraping evidence: Sanitized fixtures and captures with private access, "
                "seven-day retention and deletion"
            ),
            (
                "- Scraping observability: Durable job states, failure taxonomy, metrics, alerts "
                "and completion notifications"
            ),
        ]
    )
    content = content.replace(
        "- Web scraping: Required\n",
        f"- Web scraping: Required\n{scraping_decisions}\n",
    )
    content = content.replace(
        "Account belongs to exactly one customer.",
        (
            "Account belongs to exactly one customer. A scraping job uses one selector version "
            "and stores validated extracted records."
        ),
    )
    content = content.replace(
        "API, authorization, integration, browser, and security checks must pass.",
        (
            "API, authorization, selector accuracy, nested iframe, idempotency, browser cleanup, "
            "integration, and security checks must pass."
        ),
    )
    prd = tmp_path / "PRD.md"
    prd.write_text(content)
    assert validate_prd(prd) == []
    assert (
        validate_decision_sources(
            content, {"decision_sources": _generated_decision_sources(content)}
        )
        == []
    )


def test_prd_validator_accepts_a_complete_production_rag_contract(tmp_path: Path) -> None:
    content = _valid_generated_prd()
    content = content.replace("Background jobs: Not required", "Background jobs: Required")
    content = content.replace("RAG: Not required", "RAG: Required")
    content = content.replace(
        "Background execution: Not applicable",
        "Background execution: Celery with Redis and transactional outbox",
    )
    rag_decisions = "\n".join(
        [
            "- RAG mode: Document Q&A knowledge assistant",
            (
                "- RAG source policy: PDF format, 20 MB size, 90-day retention, 24-hour deletion, "
                "and immutable document version history"
            ),
            "- RAG authorization: Tenant and source ACL filters inside queries before retrieval",
            (
                "- RAG ingestion: Idempotent worker background pipeline to parse and chunk with "
                "bounded retry and dead-letter handling"
            ),
            (
                "- RAG embeddings: Provider model with 1536 dimensions, isolated version, and "
                "shadow re-embedding migration"
            ),
            (
                "- RAG retrieval: PostgreSQL full-text search and pgvector hybrid candidates with "
                "RRF fusion"
            ),
            (
                "- RAG generation: Provider-neutral adapter with untrusted evidence context and "
                "structured responses"
            ),
            (
                "- RAG citations and abstention: Validate every citation source span and abstain "
                "when unsupported"
            ),
            (
                "- RAG evaluation: Recall@k, groundedness, citation quality, abstention, zero "
                "leakage, p95 latency, and per-query cost thresholds"
            ),
            (
                "- RAG provider policy: 20-second timeout, bounded retry, zero-retention mode, "
                "redacted logs, and usage limits"
            ),
        ]
    )
    content = content.replace(
        "- Realtime transport: Not applicable",
        f"- Realtime transport: Not applicable\n{rag_decisions}",
    )
    content = content.replace(
        "Account belongs to exactly one customer.",
        (
            "Account belongs to exactly one customer. A knowledge base owns a source document, "
            "immutable document version, source ACL, ingestion attempt, chunk with provenance, "
            "and embedding with model version."
        ),
    )
    content = content.replace(
        "API, authorization, integration, browser, and security checks must pass.",
        (
            "API, authorization, integration, browser, retrieval, grounded-answer, citation, "
            "prompt injection, latency, and cost checks must pass."
        ),
    )
    prd = tmp_path / "PRD.md"
    prd.write_text(content)
    assert validate_prd(prd) == []


def test_generate_prd_asks_once_then_resumes_to_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "REQUIREMENTS.md").write_text(
        "Build a customer account system. Ask me for any missing architecture choices.\n"
    )
    calls = 0

    def fake_prd_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        nonlocal calls
        del project, adapter
        calls += 1
        assessment_match = re.search(r"Required assessment output: (.+)", prompt)
        candidate_match = re.search(r"Required candidate output: (.+)", prompt)
        answers_match = re.search(r"Sanitized durable answers: (.+)", prompt)
        assert assessment_match and candidate_match and answers_match
        assert "nontechnical product owner" in prompt
        assessment = Path(assessment_match.group(1))
        candidate = Path(candidate_match.group(1))
        answers = json.loads(Path(answers_match.group(1)).read_text())
        if not answers:
            assessment.write_text(
                json.dumps(
                    {
                        "status": "needs_input",
                        "questions": [
                            {
                                "id": "Q001",
                                "question": "Where should people use the first version?",
                                "reason": "This decides which user experience must be built first.",
                                "choices": ["Website", "Mobile app", "Both"],
                                "recommended_answer": "Website",
                            }
                        ],
                        "assumptions": [],
                        "decision_sources": {},
                    }
                )
            )
        else:
            generated = _valid_generated_prd()
            assessment.write_text(
                json.dumps(
                    {
                        "status": "ready",
                        "questions": [],
                        "assumptions": ["Customers already have verified accounts."],
                        "decision_sources": _generated_decision_sources(generated),
                    }
                )
            )
            candidate.write_text(generated)
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.prd._run_adapter", fake_prd_agent)
    command = [
        "generate-prd",
        "--project",
        str(tmp_path),
        "--requirements",
        "REQUIREMENTS.md",
        "--project-adapter",
        "cursor",
    ]
    assert main(command) == 2
    state = json.loads((tmp_path / ".ai" / "prd-intake" / "state.json").read_text())
    assert state["status"] == "needs_input"
    assert state["intake_contract_version"] == 2
    assert state["questions"][0]["id"] == "Q001"
    assert state["questions"][0]["recommended_answer"] == "Website"
    assert state["questions"][0]["choices"] == ["Website", "Mobile app", "Both"]
    assert not (tmp_path / "PRD.md").exists()

    assert main(command) == 2
    assert calls == 1

    state["intake_contract_version"] = 1
    (tmp_path / ".ai" / "prd-intake" / "state.json").write_text(json.dumps(state))
    assert main(command) == 2
    assert calls == 2

    assert main([*command, "--answer", "Q999=Use another stack"]) == 1
    assert calls == 2
    assert main([*command, "--answer", "Q001=React and FastAPI"]) == 0
    assert calls == 3
    assert validate_prd(tmp_path / "PRD.md") == []
    assert "AI workflow adapter: Cursor" in (tmp_path / "PRD.md").read_text()
    selection = json.loads((tmp_path / ".ai" / "selected-packs.json").read_text())
    assert selection["status"] == "ready"
    assert {item["name"] for item in selection["selected_packs"]} == {
        "base", "fastapi", "reactjs",
    }
    ready = json.loads((tmp_path / ".ai" / "prd-intake" / "state.json").read_text())
    assert ready["status"] == "ready"
    assert ready["workflow_adapter"] == "cursor"
    assert main(command) == 0
    assert calls == 3


def test_generate_prd_selects_python_package_then_builds_from_prd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "REQUIREMENTS.md").write_text(
        "Build a local Python CLI package for text conversion; no GUI or backend.\n"
    )

    def fake_prd_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        del project, adapter
        assert "python-deliverables-profile.md" in prompt
        assert "selected only after the\nPRD is ready" in prompt
        assessment = Path(re.search(r"Required assessment output: (.+)", prompt).group(1))  # type: ignore[union-attr]
        candidate = Path(re.search(r"Required candidate output: (.+)", prompt).group(1))  # type: ignore[union-attr]
        generated = _valid_python_package_prd("CLI")
        assessment.write_text(json.dumps({
            "status": "ready", "questions": [], "assumptions": [],
            "decision_sources": _generated_decision_sources(generated),
        }))
        candidate.write_text(generated)
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.prd._run_adapter", fake_prd_agent)
    assert main([
        "generate-prd", "--project", str(tmp_path),
        "--requirements", "REQUIREMENTS.md",
    ]) == 0
    assert validate_prd(tmp_path / "PRD.md") == []
    selection = json.loads((tmp_path / ".ai" / "selected-packs.json").read_text())
    assert {item["name"] for item in selection["selected_packs"]} == {"base", "desktop"}
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    assert main([
        "start-build", "--project", str(tmp_path), "--github-user", "test-user",
        "--adapter", "codex",
    ]) == 0
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["frameworks"]["python_package"] == "cli"
    assert state["frameworks"]["desktop"] == "unknown"
    assert (tmp_path / "packages" / "python" / "pyproject.toml").is_file()
    assert not (tmp_path / "apps" / "desktop").exists()


def test_prepare_project_docs_asks_up_to_five_simple_questions_then_updates_all(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "REQUIREMENTS.md").write_text(
        "Build a customer account website and API. Preserve my product decisions.\n"
    )
    (tmp_path / "TRD.md").write_text(
        "# My draft\n\nCustomers must remain isolated from one another.\n"
    )
    calls = 0

    def fake_document_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        nonlocal calls
        del project, adapter
        calls += 1
        assessment_match = re.search(r"Required assessment: (.+)", prompt)
        candidates_match = re.search(r"Required candidates: (.+)", prompt)
        answers_match = re.search(r"Sanitized durable answers: (.+)", prompt)
        source_map_match = re.search(r"Sanitized source map: (.+)", prompt)
        assert assessment_match and candidates_match and answers_match and source_map_match
        assert "plain everyday\nlanguage" in prompt
        assert "one to five" in prompt.replace("\n", " ")
        assert "Do not import, install, or probe for jsonschema" in prompt
        source_map = json.loads(Path(source_map_match.group(1)).read_text())
        assert {item["document"] for item in source_map["sources"]} == {
            "REQUIREMENTS.md",
            "TRD.md",
        }
        assessment = Path(assessment_match.group(1))
        candidates = {
            name: Path(path) for name, path in json.loads(candidates_match.group(1)).items()
        }
        answers = json.loads(Path(answers_match.group(1)).read_text())
        if not answers:
            questions = [
                {
                    "id": f"Q{number:03d}",
                    "question": f"Which outcome should apply for decision {number}?",
                    "reason": "The product owner must choose this behavior.",
                    "choices": ["Recommended behavior", "Alternative behavior"],
                    "recommended_answer": "Recommended behavior",
                }
                for number in range(1, 6)
            ]
            assessment.write_text(
                json.dumps(
                    {
                        "status": "needs_input",
                        "questions": questions,
                        "assumptions": ["Use production-safe technical defaults."],
                        "preserved_decisions": ["Customers remain isolated."],
                        "changes": [],
                        "decision_sources": {"Customer isolation": "existing-document"},
                    }
                )
            )
        else:
            generated = _valid_generated_prd()
            decision_sources = _generated_decision_sources(generated)
            decision_sources["authorization model"] = "answer"
            assessment.write_text(
                json.dumps(
                    {
                        "status": "ready",
                        "questions": [],
                        "assumptions": ["Use production-safe technical defaults."],
                        "preserved_decisions": ["Customers remain isolated."],
                        "changes": [
                            {
                                "document": name,
                                "summary": "Completed the validated document contract.",
                                "source": "requirements",
                            }
                            for name in DOCUMENTS
                        ],
                        "decision_sources": decision_sources,
                    }
                )
            )
            candidates["PRD.md"].write_text(generated)
            for name in DOCUMENTS.keys() - {"PRD.md"}:
                candidates[name].write_text(_valid_supplemental_document(name))
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.documents._run_adapter", fake_document_agent)
    command = [
        "prepare-project-docs",
        "--project",
        str(tmp_path),
        "--requirements",
        "REQUIREMENTS.md",
    ]
    assert main(command) == 2
    intake = json.loads((tmp_path / ".ai/project-documents/state.json").read_text())
    assert len(intake["questions"]) == 5
    assert (tmp_path / "TRD.md").read_text().startswith("# My draft")
    assert not (tmp_path / "PRD.md").exists()
    assert main(command) == 2
    assert calls == 1
    answers = [
        value
        for number in range(1, 6)
        for value in ("--answer", f"Q{number:03d}=Recommended behavior")
    ]
    assert main([*command, *answers]) == 0
    assert calls == 2
    assert validate_document_set(tmp_path) == []
    assert all((tmp_path / name).is_file() for name in DOCUMENTS)
    ready = json.loads((tmp_path / ".ai/project-documents/state.json").read_text())
    assert ready["status"] == "ready"
    assert ready["preserved_decisions"] == ["Customers remain isolated."]
    assert main(command) == 0
    assert calls == 2

    (tmp_path / "TRD.md").write_text(
        (tmp_path / "TRD.md").read_text() + "\nA user changed this validated document.\n"
    )
    assert (
        main(
            [
                "start-design",
                "--project",
                str(tmp_path),
                "--prd",
                "PRD.md",
                "--github-user",
                "test-user",
                "--frontend",
                "react",
                "--backend",
                "fastapi",
            ]
        )
        == 1
    )
    capsys.readouterr()
    assert main(["build", "--project", str(tmp_path), "--execute", "--adapter", "codex"]) == 1
    assert "$prepare-project-docs" in capsys.readouterr().err


def test_prepare_project_docs_supports_python_package_without_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "REQUIREMENTS.md").write_text(
        "Build a local Python CLI package; no GUI or backend.\n"
    )

    def fake_document_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        del project, adapter
        assert "Require\nPostgreSQL only when a backend is selected" in prompt
        assessment = Path(re.search(r"Required assessment: (.+)", prompt).group(1))  # type: ignore[union-attr]
        candidates = json.loads(re.search(r"Required candidates: (.+)", prompt).group(1))  # type: ignore[union-attr]
        generated = _valid_python_package_prd("CLI")
        assessment.write_text(json.dumps({
            "status": "ready", "questions": [], "assumptions": [],
            "preserved_decisions": [], "changes": [],
            "decision_sources": _generated_decision_sources(generated),
        }))
        for name, candidate in candidates.items():
            Path(candidate).write_text(
                generated if name == "PRD.md" else _valid_python_supplemental_document(name)
            )
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.documents._run_adapter", fake_document_agent)
    assert main([
        "prepare-project-docs", "--project", str(tmp_path),
        "--requirements", "REQUIREMENTS.md",
    ]) == 0
    assert validate_document_set(tmp_path) == []
    selection = json.loads((tmp_path / ".ai" / "selected-packs.json").read_text())
    assert {item["name"] for item in selection["selected_packs"]} == {"base", "desktop"}
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    assert main([
        "start-build", "--project", str(tmp_path), "--github-user", "test-user",
        "--adapter", "codex",
    ]) == 0
    assert (tmp_path / "packages" / "python" / "pyproject.toml").is_file()


def test_prepare_project_docs_blocks_secrets_in_user_written_drafts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential = "real-secret-value-that-must-not-survive"
    (tmp_path / "PRD.md").write_text("# Draft\n")
    (tmp_path / "TRD.md").write_text(f"API_TOKEN={credential}\n")
    called = False

    def forbidden_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        nonlocal called
        del project, adapter, prompt
        called = True
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.documents._run_adapter", forbidden_agent)
    assert main(["prepare-project-docs", "--project", str(tmp_path)]) == 2
    assert called is False
    durable = "\n".join(
        path.read_text()
        for path in (tmp_path / ".ai/project-documents").rglob("*")
        if path.is_file()
    )
    assert credential not in durable


def test_prepare_project_docs_repairs_only_the_failed_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "REQUIREMENTS.md").write_text("Build an account website and API.\n")
    calls = 0
    preserved: dict[str, str] = {}

    def repair_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        nonlocal calls
        del project, adapter
        calls += 1
        assessment_match = re.search(r"Required assessment: (.+)", prompt)
        candidates_match = re.search(r"Required candidates: (.+)", prompt)
        assert assessment_match and candidates_match
        assessment = Path(assessment_match.group(1))
        candidates = {
            name: Path(path) for name, path in json.loads(candidates_match.group(1)).items()
        }
        generated = _valid_generated_prd()
        assessment.write_text(
            json.dumps(
                {
                    "status": "ready",
                    "questions": [],
                    "assumptions": [],
                    "preserved_decisions": [],
                    "changes": [],
                    "decision_sources": _generated_decision_sources(generated),
                }
            )
        )
        if calls == 1:
            candidates["PRD.md"].write_text(generated)
            for name in DOCUMENTS.keys() - {"PRD.md"}:
                candidates[name].write_text(_valid_supplemental_document(name))
            candidates["TRD.md"].write_text("# Invalid TRD\n")
            preserved.update(
                {
                    name: path.read_text()
                    for name, path in candidates.items()
                    if name != "TRD.md"
                }
            )
        else:
            assert "Repair only these candidate files: TRD.md" in prompt
            assert all(
                candidates[name].read_text() == content for name, content in preserved.items()
            )
            candidates["TRD.md"].write_text(_valid_supplemental_document("TRD.md"))
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.documents._run_adapter", repair_agent)
    assert (
        main(
            [
                "prepare-project-docs",
                "--project",
                str(tmp_path),
                "--requirements",
                "REQUIREMENTS.md",
            ]
        )
        == 0
    )
    assert calls == 2
    validation = json.loads((tmp_path / ".ai/project-documents/validation.json").read_text())
    assert validation == {"attempt": 2, "failures": [], "passed": True}


def test_generate_prd_blocks_and_redacts_supplied_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    access_value = "AKIA" + "A" * 16
    credential_value = "-".join(("real", "secret", "value"))
    (tmp_path / "REQUIREMENTS.md").write_text(
        "Build an account system.\n"
        f"AWS_ACCESS_KEY_ID={access_value}\n"
        f"AWS_SECRET_ACCESS_KEY={credential_value}\n"
    )
    called = False

    def forbidden_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        nonlocal called
        del project, adapter, prompt
        called = True
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.prd._run_adapter", forbidden_agent)
    assert (
        main(
            [
                "generate-prd",
                "--project",
                str(tmp_path),
                "--requirements",
                "REQUIREMENTS.md",
            ]
        )
        == 2
    )
    assert called is False
    intake_text = "\n".join(
        path.read_text() for path in (tmp_path / ".ai" / "prd-intake").glob("*")
    )
    assert access_value not in intake_text
    assert credential_value not in intake_text
    assert "credentials_blocked" in intake_text


def test_generate_prd_repairs_one_invalid_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "REQUIREMENTS.md").write_text(
        "Build a React account client with a FastAPI backend for registered customers.\n"
    )
    calls = 0

    def repairing_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        nonlocal calls
        del project, adapter
        calls += 1
        assessment = Path(re.search(r"Required assessment output: (.+)", prompt).group(1))  # type: ignore[union-attr]
        candidate = Path(re.search(r"Required candidate output: (.+)", prompt).group(1))  # type: ignore[union-attr]
        generated = _valid_generated_prd()
        assessment.write_text(
            json.dumps(
                {
                    "status": "ready",
                    "questions": [],
                    "assumptions": [],
                    "decision_sources": _generated_decision_sources(generated),
                }
            )
        )
        candidate.write_text("# Invalid draft\n" if calls == 1 else generated)
        if calls == 2:
            assert "Repair these deterministic validation failures" in prompt
            assert "missing exact document title" in prompt
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.prd._run_adapter", repairing_agent)
    assert (
        main(
            [
                "generate-prd",
                "--project",
                str(tmp_path),
                "--requirements",
                "REQUIREMENTS.md",
            ]
        )
        == 0
    )
    assert calls == 2
    assert validate_prd(tmp_path / "PRD.md") == []


def test_prd_intake_allows_obvious_credential_placeholders() -> None:
    text = (
        "AWS_ACCESS_KEY_ID=<your aws access key id>\n"
        "AWS_SECRET_ACCESS_KEY=<your aws secret access key>\n"
        "AWS_SESSION_TOKEN=<optional temporary session token>\n"
    )
    sanitized, findings = sanitize_text(text)
    assert sanitized == text
    assert findings == []


@pytest.mark.parametrize(
    ("frontend", "backend", "aws"),
    [
        ("react", "fastapi", False),
        ("nextjs", "django-drf", False),
        ("react", "django-drf", True),
        ("nextjs", "fastapi", True),
    ],
)
def test_prd_validator_accepts_complete_selected_stack_profiles(
    tmp_path: Path, frontend: str, backend: str, aws: bool
) -> None:
    prd = tmp_path / "PRD.md"
    content = _valid_generated_prd(frontend, backend, aws)
    prd.write_text(content)
    assert validate_prd(prd) == []
    assert (
        validate_decision_sources(
            content, {"decision_sources": _generated_decision_sources(content)}
        )
        == []
    )


def test_prd_validator_accepts_flutter_profile(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    content = _valid_generated_prd("nextjs", "django-drf", mobile=True)
    prd.write_text(content)
    assert validate_prd(prd) == []
    assert (
        validate_decision_sources(
            content, {"decision_sources": _generated_decision_sources(content)}
        )
        == []
    )


def test_prd_validator_rejects_old_shallow_profile(tmp_path: Path) -> None:
    content = _valid_generated_prd()
    start = content.index("## Architecture and Capability Decisions")
    end = content.index("## Product Summary")
    prd = tmp_path / "PRD.md"
    prd.write_text(content[:start] + content[end:])
    failures = validate_prd(prd)
    assert "missing heading: ## Architecture and Capability Decisions" in failures
    assert "missing architecture decision: database engine" in failures
    assert "missing architecture decision: background jobs" in failures


def test_prd_validator_rejects_assumed_user_owned_decision() -> None:
    content = _valid_generated_prd()
    sources = _generated_decision_sources(content)
    sources["authorization model"] = "assumption"
    assert validate_decision_sources(content, {"decision_sources": sources}) == [
        "user-owned architecture decision requires an explicit answer: authorization model"
    ]


def test_prd_validator_rejects_missing_decision_provenance() -> None:
    content = _valid_generated_prd()
    sources = _generated_decision_sources(content)
    del sources["pagination policy"]
    assert validate_decision_sources(content, {"decision_sources": sources}) == [
        "architecture decision has no source: pagination policy"
    ]


def test_prd_validator_rejects_empty_section_and_unmeasurable_nfr(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    content = (
        _valid_generated_prd()
        .replace(
            "## Product Summary\n\nA customer account system for registered customers.",
            "## Product Summary\n\n",
        )
        .replace(
            "The account API responds within 300 ms at p95 under expected peak traffic.",
            "The account API should be fast.",
        )
    )
    prd.write_text(content)
    failures = validate_prd(prd)
    assert "empty required section: ## Product Summary" in failures
    assert "non-functional requirements need a measurable numeric target" in failures


def test_prd_validator_rejects_incomplete_aws_recovery_profile(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    content = _valid_generated_prd(aws=True).replace("- Recovery point objective: 15 minutes\n", "")
    prd.write_text(content)
    assert "missing architecture decision: recovery point objective" in validate_prd(prd)


def test_prd_validator_requires_durable_background_execution(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    content = _valid_generated_prd().replace(
        "Background jobs: Not required", "Background jobs: Required"
    )
    prd.write_text(content)
    assert "invalid architecture decision for background execution: Not applicable" in validate_prd(
        prd
    )


def test_explicit_nextjs_directive_allows_react_ecosystem_context(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    content = _valid_generated_prd("nextjs", "fastapi").replace(
        "A customer account system for registered customers.",
        "A customer account system using the React ecosystem for registered customers.",
    )
    prd.write_text(content)
    assert detect_prd_frameworks(prd)["frontend"] == "nextjs"
    assert validate_prd(prd) == []


def test_local_aws_env_is_loaded_only_when_ignored_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_git(tmp_path, "init")[0] == 0
    (tmp_path / ".gitignore").write_text(".env\n")
    access_key = "AKIAEXAMPLELOCAL"
    credential_value = "-".join(("local", "secret", "example"))
    cloudflare_token = "-".join(("example", "cloudflare", "token"))
    (tmp_path / ".env").write_text(
        f"AWS_ACCESS_KEY_ID={access_key}\n"
        f"AWS_SECRET_ACCESS_KEY={credential_value}\n"
        "AWS_REGION=ap-southeast-1\n"
        "AWS_SESSION_TOKEN=<optional temporary session token>\n"
        f"CLOUDFLARE_API_TOKEN={cloudflare_token}\n"
        "APPLICATION_SECRET=must-not-be-loaded\n"
    )
    for key in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_REGION",
        "CLOUDFLARE_API_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)

    loaded = _load_local_aws_environment(tmp_path)
    assert loaded == {
        "AWS_ACCESS_KEY_ID": access_key,
        "AWS_SECRET_ACCESS_KEY": credential_value,
        "AWS_REGION": "ap-southeast-1",
        "CLOUDFLARE_API_TOKEN": cloudflare_token,
    }
    assert "APPLICATION_SECRET" not in loaded

    manifest = tmp_path / ".ai" / "test-commands.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps(
            {
                "commands": {
                    "deploy-staging": [
                        {
                            "argv": [
                                sys.executable,
                                "-c",
                                "import os; print(os.environ['AWS_ACCESS_KEY_ID']); "
                                "print(os.environ['AWS_SECRET_ACCESS_KEY']); "
                                "print(os.environ['CLOUDFLARE_API_TOKEN'])",
                            ],
                            "cwd": ".",
                        }
                    ]
                }
            }
        )
    )
    report = run_command_groups(tmp_path, ["deploy-staging"], environment=loaded)
    output = str(report["results"][0]["stdout_tail"])
    assert access_key not in output
    assert credential_value not in output
    assert cloudflare_token not in output
    assert output.count("[REDACTED]") == 3


def test_local_aws_env_rejects_incomplete_key_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run_git(tmp_path, "init")[0] == 0
    (tmp_path / ".gitignore").write_text(".env\n")
    (tmp_path / ".env").write_text("AWS_ACCESS_KEY_ID=AKIAEXAMPLELOCAL\n")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    with pytest.raises(RuntimeError, match="incomplete AWS access key pair"):
        _load_local_aws_environment(tmp_path)


def test_test_all_executes_every_configured_verification_group(tmp_path: Path) -> None:
    manifest = tmp_path / ".ai" / "test-commands.json"
    manifest.parent.mkdir(parents=True)
    specification = [{"argv": [sys.executable, "-c", "pass"], "cwd": "."}]
    manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "commands": {
                    group: specification
                    for group in (
                        "backend", "frontend", "generate-client", "contract", "integration",
                        "e2e",
                    )
                },
            }
        )
    )

    assert main(["test", "--project", str(tmp_path), "--all", "--execute"]) == 0
    report = json.loads((tmp_path / "artifacts" / "tests" / "command-results.json").read_text())
    assert [result["group"] for result in report["results"]] == [
        "backend",
        "frontend",
        "generate-client",
        "contract",
        "integration",
        "e2e",
    ]


def test_backend_test_manifest_is_valid_before_client_commands_exist(tmp_path: Path) -> None:
    manifest = tmp_path / ".ai" / "test-commands.json"
    manifest.parent.mkdir(parents=True)
    specification = [{"argv": [sys.executable, "-c", "pass"], "cwd": "."}]
    manifest.write_text(json.dumps({
        "version": 1,
        "commands": {
            "backend": specification,
            "generate-client": specification,
            "contract": specification,
        },
    }))

    _validate_project_test_commands(tmp_path, "backend")
    payload = json.loads(manifest.read_text())
    del payload["commands"]["contract"]
    manifest.write_text(json.dumps(payload))
    with pytest.raises(RuntimeError, match="missing backend groups"):
        _validate_project_test_commands(tmp_path, "backend")


def test_backend_feature_cache_excludes_phase_owned_rag_evaluation_data(tmp_path: Path) -> None:
    dataset = tmp_path / "tests" / "rag" / "evaluation" / "dataset.v1.json"
    dataset.parent.mkdir(parents=True)
    dataset.write_text("{}")
    feature = {"allowed_paths": ["tests/rag/**"], "inputs": []}

    assert "tests/rag/evaluation/dataset.v1.json" not in _feature_input_files(
        tmp_path, feature
    )


def test_design_cache_ignores_identical_versioned_openapi_alias(tmp_path: Path) -> None:
    api = tmp_path / "docs" / "api"
    api.mkdir(parents=True)
    contract = '{"openapi":"3.1.0"}'
    (api / "openapi.v1.json").write_text(contract)
    before = _node_input_files(tmp_path, "design", "create-design-specification")

    (api / "openapi.json").write_text(contract)
    after = _node_input_files(tmp_path, "design", "create-design-specification")

    assert after == before


def test_frontend_prerequisite_fingerprint_ignores_generated_client_changes(
    tmp_path: Path,
) -> None:
    backend = tmp_path / "apps" / "backend" / "core.py"
    backend.parent.mkdir(parents=True)
    backend.write_text("runtime = 1\n")
    approved = tmp_path / "HTML" / "approved" / "index.html"
    approved.parent.mkdir(parents=True)
    approved.write_text("<title>Approved</title>")
    api = tmp_path / "docs" / "api" / "openapi.v1.json"
    api.parent.mkdir(parents=True)
    api.write_text("{}")
    evidence = tmp_path / ".ai" / "evidence"
    (evidence / "design").mkdir(parents=True)
    for relative in (
        "backend-verification.json",
        "database-verification.json",
        "design/owner-approval.json",
    ):
        (evidence / relative).write_text("{}")

    first = _frontend_prerequisite_fingerprint(tmp_path)["sha256"]
    client = tmp_path / "packages" / "api-client" / "typescript" / "client.ts"
    client.parent.mkdir(parents=True)
    client.write_text("export const generated = true\n")
    assert _frontend_prerequisite_fingerprint(tmp_path)["sha256"] == first

    backend.write_text("runtime = 2\n")
    assert _frontend_prerequisite_fingerprint(tmp_path)["sha256"] != first


def test_backend_cache_ignores_celery_beat_runtime_files(tmp_path: Path) -> None:
    backend = tmp_path / "apps/backend"
    backend.mkdir(parents=True)
    (backend / "app.py").write_text("app = True\n")
    first = _backend_prerequisite_fingerprint(tmp_path)["sha256"]
    for name in ("celerybeat-schedule", "celerybeat-schedule-shm", "celerybeat-schedule-wal"):
        (backend / name).write_text("runtime state")
    assert _backend_prerequisite_fingerprint(tmp_path)["sha256"] == first
    assert not any(
        "celerybeat-schedule" in path
        for path in _node_input_files(tmp_path, "backend", "verify-backend")
    )


def test_project_owned_test_script_resolves_from_declared_cwd(tmp_path: Path) -> None:
    scripts = tmp_path / "apps" / "backend" / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / "check.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    manifest = tmp_path / ".ai" / "test-commands.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "commands": {"backend": [{"argv": ["./scripts/check.sh"], "cwd": "apps/backend"}]},
            }
        )
    )
    report = run_command_groups(tmp_path, ["backend"])
    assert report["passed"] is True


def test_test_command_manifest_allows_phase_specific_check_groups() -> None:
    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "schemas/test-commands.schema.json").read_text()
    )
    command = {"argv": ["true"], "cwd": "."}
    manifest = {
        "version": 1,
        "commands": {
            "backend": [command],
            "frontend": [command],
            "frontend-scaffold": [command],
            "frontend-live": [command],
        },
    }
    assert not list(Draft202012Validator(schema).iter_errors(manifest))


def test_frontend_feature_contract_can_repair_local_service_routing(tmp_path: Path) -> None:
    contract = _complete_task_contract(
        tmp_path,
        "frontend/implement-frontend-slices/auth-profile",
        "frontend",
        [],
        {},
        {"feature_id": "auth-profile", "allowed_paths": ["apps/frontend/src/features/profile/**"]},
        required_output=".ai/evidence/features/auth-profile/frontend.json",
        verification="evidence-schema",
    )
    assert "compose.frontend.yaml" in contract["allowed_paths"]


def test_failure_hook_persists_and_groups_terminal_command_errors(tmp_path: Path) -> None:
    command = ["test", "--project", str(tmp_path), "--scope", "backend", "--execute"]
    assert main(command) == 2
    assert main(command) == 2

    events = (tmp_path / ".ai" / "issues" / "events.jsonl").read_text().splitlines()
    issues = json.loads((tmp_path / ".ai" / "issues" / "issues.json").read_text())
    summary = issue_summary(tmp_path)
    report = (tmp_path / ".ai" / "issues" / "REPORT.md").read_text()
    assert len(events) == 2
    assert len(issues["issues"]) == 1
    assert issues["issues"][0]["occurrences"] == 2
    assert summary["total_occurrences"] == 2
    assert summary["unresolved"] == 1
    assert "ISSUE-000001" in report

    manifest = tmp_path / ".ai" / "test-commands.json"
    manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "commands": {"backend": [{"argv": [sys.executable, "-c", "pass"], "cwd": "."}]},
            }
        )
    )
    assert main(command) == 0
    recovered = issue_summary(tmp_path)
    assert recovered["total_occurrences"] == 2
    assert recovered["unresolved"] == 0
    assert recovered["resolved"] == 1


def test_failure_hook_redacts_secret_values(tmp_path: Path) -> None:
    track_build_issue(
        tmp_path,
        source="test",
        message="database failed password=do-not-store Bearer abc.def.ghi",
        command="start-build",
    )
    stored = "\n".join(path.read_text() for path in (tmp_path / ".ai" / "issues").iterdir())
    assert "do-not-store" not in stored
    assert "abc.def.ghi" not in stored
    assert "[REDACTED]" in stored


def test_detects_frameworks() -> None:
    assert detect(["apps/frontend/next.config.ts", "apps/backend/manage.py"]) == {
        "frontend": "nextjs",
        "mobile": "unknown",
        "desktop": "unknown",
        "backend": "django-drf",
        "reasons": ["Django manage.py detected"],
    }


def test_resolves_supported_frameworks_declared_in_prd(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text(
        "# Stack\n\nFrontend framework: Next.js\nBackend framework: Django REST Framework\n"
    )
    assert detect_prd_frameworks(prd) == {"frontend": "nextjs", "backend": "django-drf"}
    assert resolve_frameworks(prd) == {
        "frontend": "nextjs",
        "mobile": "unknown",
        "desktop": "unknown",
        "python_package": "unknown",
        "backend": "django-drf",
        "deployment": "unknown",
    }


def test_resolves_flutter_mobile_declared_in_prd(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text("# Stack\n\nMobile framework: Flutter\nBackend framework: FastAPI\n")
    assert detect_prd_frameworks(prd) == {"mobile": "flutter", "backend": "fastapi"}
    assert resolve_frameworks(prd) == {
        "frontend": "unknown",
        "mobile": "flutter",
        "desktop": "unknown",
        "python_package": "unknown",
        "backend": "fastapi",
        "deployment": "unknown",
    }


def test_resolves_pyside6_desktop_without_backend(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text("# Desktop pet\n\nDesktop framework: Qt for Python (PySide6)\n")
    assert detect_prd_frameworks(prd) == {"desktop": "pyside6"}
    assert resolve_frameworks(prd) == {
        "frontend": "unknown",
        "mobile": "unknown",
        "desktop": "pyside6",
        "python_package": "unknown",
        "backend": "unknown",
        "deployment": "unknown",
    }

    prd.write_text("# Desktop pet\n\nDesktop framework: Python Desktop\n")
    assert detect_prd_frameworks(prd) == {"desktop": "pyside6"}
    assert resolve_frameworks(prd, desktop="python")["desktop"] == "pyside6"


@pytest.mark.parametrize("mode", ["library", "CLI", "both"])
def test_resolves_standalone_python_package(tmp_path: Path, mode: str) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text(f"# Tool\n\nPython package: {mode}\n")
    assert resolve_frameworks(prd)["python_package"] == mode.lower()
    assert resolve_frameworks(prd)["desktop"] == "unknown"


def test_resolves_gui_and_package_together(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text("# Companion\n\nDesktop framework: Python Desktop\nPython package: both\n")
    assert resolve_frameworks(prd)["desktop"] == "pyside6"
    assert resolve_frameworks(prd)["python_package"] == "both"


@pytest.mark.parametrize("gui", [False, True])
def test_validates_generated_python_package_prd_without_backend(
    tmp_path: Path, gui: bool
) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text(_valid_python_package_prd("CLI", gui=gui))
    assert validate_prd(prd) == []
    resolved = resolve_frameworks(prd)
    assert resolved["python_package"] == "cli"
    assert resolved["desktop"] == ("pyside6" if gui else "unknown")
    assert resolved["backend"] == "unknown"


def test_rejects_unsupported_prd_framework_declaration(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text("# Stack\n\nFrontend framework: Vue.js\nBackend framework: FastAPI\n")
    with pytest.raises(RuntimeError, match="unsupported frontend framework declaration"):
        resolve_frameworks(prd)


def test_rejects_conflicting_command_and_prd_frameworks(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text("# Stack\n\nFrontend: React\nBackend: FastAPI\n")
    with pytest.raises(RuntimeError, match="frontend framework conflict"):
        resolve_frameworks(prd, frontend="nextjs")


def test_plain_frontend_description_is_not_treated_as_framework_declaration(
    tmp_path: Path,
) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text("# Product\n\nFrontend: responsive customer dashboard\n")
    assert resolve_frameworks(prd) == {
        "frontend": "unknown",
        "mobile": "unknown",
        "desktop": "unknown",
        "python_package": "unknown",
        "backend": "unknown",
        "deployment": "unknown",
    }


def test_detects_only_explicit_aws_deployment_declaration(tmp_path: Path) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text(
        "# Stack\n\nFrontend framework: React\nBackend framework: FastAPI\n"
        "Deployment provider: AWS\n\n- OPS-001 Store files in S3.\n"
    )
    assert resolve_frameworks(prd)["deployment"] == "aws"
    prd.write_text(
        "# Product\n\nFrontend framework: React\nBackend framework: FastAPI\n"
        "\n- OPS-001 Integrate an AWS-compatible object service.\n"
    )
    assert resolve_frameworks(prd)["deployment"] == "unknown"
    prd.write_text(
        "# Stack\n\nFrontend framework: React\nBackend framework: FastAPI\n"
        "Deployment provider: AWS and GCP\n"
    )
    with pytest.raises(RuntimeError, match="unsupported deployment provider"):
        resolve_frameworks(prd)


def _write_token_image(path: Path) -> None:
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"token-image")


def test_parses_canonical_token_route_with_multiple_ordered_images(tmp_path: Path) -> None:
    token_dir = tmp_path / "frontend" / "TKN001"
    token_dir.mkdir(parents=True)
    (token_dir / "TOKEN.md").write_text("# Login layout\n\n## Description\nFix the layout.\n")
    for name in ("current2.png", "expected2.png", "current1.png", "expected1.png"):
        _write_token_image(token_dir / name)

    token = parse_token(tmp_path, "frontend/TKN001/TOKEN.md")

    assert token["area"] == "frontend"
    assert token["images"] == {
        "current": ["frontend/TKN001/current1.png", "frontend/TKN001/current2.png"],
        "expected": ["frontend/TKN001/expected1.png", "frontend/TKN001/expected2.png"],
    }


def test_rejects_invalid_token_route_and_image_number_gap(tmp_path: Path) -> None:
    wrong = tmp_path / "tokens" / "TKN001"
    wrong.mkdir(parents=True)
    (wrong / "TOKEN.md").write_text("# Bug\n\n## Description\nFix it.\n")
    with pytest.raises(RuntimeError, match="token path must be frontend"):
        parse_token(tmp_path, "tokens/TKN001/TOKEN.md")

    token_dir = tmp_path / "backend" / "TKN002"
    token_dir.mkdir(parents=True)
    (token_dir / "TOKEN.md").write_text("# API bug\n\n## Description\nFix it.\n")
    _write_token_image(token_dir / "current2.png")
    with pytest.raises(RuntimeError, match="consecutively numbered from 1"):
        parse_token(tmp_path, "backend/TKN002/TOKEN.md")


def _initialize_token_repository(project: Path, area: str, branch: str) -> None:
    remote = project.parent / f"{project.name}-remote.git"
    remote.mkdir()
    assert run_git(remote, "init", "--bare")[0] == 0
    assert run_git(project, "init")[0] == 0
    assert run_git(project, "switch", "-c", branch)[0] == 0
    assert run_git(project, "config", "user.name", "Token Test")[0] == 0
    assert run_git(project, "config", "user.email", "token@example.com")[0] == 0
    (project / ".gitignore").write_text(".ai/\n")
    application = project / "apps" / area
    application.mkdir(parents=True)
    (application / ".keep").write_text("base\n")
    assert run_git(project, "add", ".gitignore", f"apps/{area}/.keep")[0] == 0
    assert run_git(project, "commit", "-m", "chore: initialize token test")[0] == 0
    assert run_git(project, "remote", "add", "origin", str(remote))[0] == 0
    assert run_git(project, "push", "--set-upstream", "origin", branch)[0] == 0


@pytest.mark.parametrize(
    ("area", "framework", "changed_path", "base_branch"),
    [
        ("frontend", "react", "apps/frontend/fix.tsx", "dolan001"),
        ("mobile", "flutter", "apps/mobile/lib/fix.dart", "dolan-mobile"),
        ("desktop", "pyside6", "apps/desktop/src/animations/fix.py", "dolan-desktop"),
        ("backend", "fastapi", "apps/backend/fix.py", "dolan002"),
        ("frontend", "nextjs", "apps/frontend/fix.tsx", "main"),
    ],
)
def test_resolve_token_verifies_and_reuses_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    area: str,
    framework: str,
    changed_path: str,
    base_branch: str,
) -> None:
    StateStore(tmp_path).create(
        project_id="token-test",
        mode="new",
        frontend=framework if area == "frontend" else "react",
        backend=framework if area == "backend" else "fastapi",
        baseline=None,
        branch=None,
        assumptions=[],
        mobile=framework if area == "mobile" else "unknown",
        desktop=framework if area == "desktop" else "unknown",
    )
    _initialize_token_repository(tmp_path, area, base_branch)
    token_dir = tmp_path / area / "TKN001"
    token_dir.mkdir(parents=True)
    (token_dir / "TOKEN.md").write_text("# Scoped fix\n\n## Description\nResolve it.\n")
    calls: list[str] = []
    pull_request_arguments: list[str] = []

    def fake_token_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        del adapter
        assert "build-context-bundle/SKILL.md" in prompt
        assert "recover-failure/SKILL.md" not in prompt
        bundle_match = re.search(r"Bounded context bundle: (.+)", prompt)
        assert bundle_match
        bundle = json.loads(Path(bundle_match.group(1)).read_text())
        assert bundle["version"] == 2
        assert len(bundle["selected_files"]) <= 12
        assert bundle["selected_characters"] <= 60000
        contract = bundle["task_contract"]
        assert contract["status"] == "READY"
        schema = json.loads(
            (
                Path(__file__).resolve().parents[1] / "base/schemas/task-contract.schema.json"
            ).read_text()
        )
        Draft202012Validator(schema).validate(contract)
        leases = json.loads((project / ".ai/path-leases.json").read_text())["leases"]
        assert len(leases) == 1
        assert leases[0]["task_id"] == contract["task_id"]
        assert leases[0]["paths"] == contract["allowed_paths"]
        assert "`jsonschema`" in prompt
        assert "orchestrator" in prompt
        selected = {item["path"] for item in bundle["selected_files"]}
        assert f"{area}/TKN001/TOKEN.md" in selected
        assert bundle["prior_failure"] is None
        if "Required plan:" in prompt:
            calls.append("diagnosis")
            plan_match = re.search(r"Required plan: (.+)", prompt)
            assert plan_match
            Path(plan_match.group(1)).write_text(
                json.dumps(
                    {
                        "summary": "Resolve scoped token",
                        "diagnosis": "The scoped implementation is incomplete.",
                        "steps": ["Apply the scoped correction."],
                        "files": [changed_path],
                        "checks": ["Run the focused test."],
                        "risks": [],
                    }
                )
            )
            return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}
        calls.append("implementation")
        assert ".ai/token-runs/TKN001/plan.json" in selected
        changed = project / changed_path
        changed.parent.mkdir(parents=True, exist_ok=True)
        changed.write_text("resolved\n")
        evidence_match = re.search(r"Required evidence: (.+)", prompt)
        assert evidence_match
        Path(evidence_match.group(1)).write_text(
            json.dumps(
                {
                    "verified": True,
                    "summary": "Resolved scoped token",
                    "changed_paths": [changed_path],
                    "checks": [{"name": "focused", "passed": True}],
                    "scope_expansions": [],
                }
            )
        )
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    def fake_gh(project: Path, *arguments: str) -> tuple[int, str]:
        del project
        if arguments[:2] == ("pr", "view"):
            return 1, "not found"
        pull_request_arguments.extend(arguments)
        return 0, "https://github.com/example/project/pull/1"

    monkeypatch.setattr("ai_workflow.tokens._run_adapter", fake_token_agent)
    monkeypatch.setattr("ai_workflow.tokens._run_gh", fake_gh)
    arguments = [
        "resolve-token",
        "--project",
        str(tmp_path),
        "--token",
        f"{area}/TKN001/TOKEN.md",
    ]
    assert main(arguments) == 0
    waiting = json.loads((tmp_path / ".ai" / "token-runs" / "TKN001" / "state.json").read_text())
    assert waiting["status"] == "awaiting_approval"
    assert waiting["base_branch"] == base_branch
    assert run_git(tmp_path, "branch", "--show-current")[1] == base_branch
    assert main([*arguments, "--approve", "--github-user", "test-user"]) == 0
    assert main(arguments) == 0
    assert calls == ["diagnosis", "implementation"]
    token_state = json.loads(
        (tmp_path / ".ai" / "token-runs" / "TKN001" / "state.json").read_text()
    )
    assert token_state["status"] == "pr_created"
    assert token_state["base_branch"] == base_branch
    assert token_state["source_branch"] == "ai/test-user/tkn001"
    assert pull_request_arguments[pull_request_arguments.index("--base") + 1] == base_branch
    assert (
        pull_request_arguments[pull_request_arguments.index("--head") + 1] == "ai/test-user/tkn001"
    )


def test_token_diagnosis_does_not_retry_environment_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    StateStore(tmp_path).create(
        project_id="token-test",
        mode="new",
        frontend="react",
        backend="fastapi",
        baseline=None,
        branch=None,
        assumptions=[],
    )
    _initialize_token_repository(tmp_path, "frontend", "dolan-quota")
    token_dir = tmp_path / "frontend" / "TKN004"
    token_dir.mkdir(parents=True)
    (token_dir / "TOKEN.md").write_text("# UI fix\n\n## Description\nResolve it.\n")
    attempts = 0

    def unavailable_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        nonlocal attempts
        del project, adapter, prompt
        attempts += 1
        return {
            "returncode": 1,
            "stdout_tail": "",
            "stderr_tail": "Usage limit reached. Purchase more credits.",
        }

    monkeypatch.setattr("ai_workflow.tokens._run_adapter", unavailable_agent)
    arguments = [
        "resolve-token",
        "--project",
        str(tmp_path),
        "--token",
        "frontend/TKN004/TOKEN.md",
    ]
    assert main(arguments) == 1
    assert attempts == 1


def test_resolve_token_blocks_changes_outside_area_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    StateStore(tmp_path).create(
        project_id="token-test",
        mode="new",
        frontend="react",
        backend="fastapi",
        baseline=None,
        branch=None,
        assumptions=[],
    )
    _initialize_token_repository(tmp_path, "frontend", "dolan003")
    token_dir = tmp_path / "frontend" / "TKN003"
    token_dir.mkdir(parents=True)
    (token_dir / "TOKEN.md").write_text("# UI fix\n\n## Description\nResolve it.\n")
    implementation_attempts = 0

    def unsafe_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        nonlocal implementation_attempts
        del adapter
        assert "build-context-bundle/SKILL.md" in prompt
        bundle_match = re.search(r"Bounded context bundle: (.+)", prompt)
        assert bundle_match
        bundle = json.loads(Path(bundle_match.group(1)).read_text())
        assert len(bundle["selected_files"]) <= 12
        assert bundle["selected_characters"] <= 60000
        if "Required plan:" in prompt:
            assert "recover-failure/SKILL.md" not in prompt
            assert bundle["prior_failure"] is None
            plan_match = re.search(r"Required plan: (.+)", prompt)
            assert plan_match
            Path(plan_match.group(1)).write_text(
                json.dumps(
                    {
                        "summary": "Resolve UI token",
                        "diagnosis": "The UI implementation is incomplete.",
                        "steps": ["Correct the frontend."],
                        "files": ["apps/frontend/fix.tsx"],
                        "checks": ["Run frontend tests."],
                        "risks": [],
                    }
                )
            )
            return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}
        implementation_attempts += 1
        if implementation_attempts == 1:
            assert "recover-failure/SKILL.md" not in prompt
            assert bundle["prior_failure"] is None
        else:
            assert "recover-failure/SKILL.md" in prompt
            assert "outside frontend scope" in bundle["prior_failure"]
        changed = project / "apps" / "backend" / "unsafe.py"
        changed.parent.mkdir(parents=True, exist_ok=True)
        changed.write_text("unsafe\n")
        evidence_match = re.search(r"Required evidence: (.+)", prompt)
        assert evidence_match
        Path(evidence_match.group(1)).write_text(
            json.dumps(
                {
                    "verified": True,
                    "summary": "unsafe",
                    "changed_paths": ["apps/backend/unsafe.py"],
                    "checks": [{"name": "focused", "passed": True}],
                    "scope_expansions": [],
                }
            )
        )
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.tokens._run_adapter", unsafe_agent)
    monkeypatch.setattr(
        "ai_workflow.tokens._run_gh",
        lambda project, *arguments: (0, "https://github.com/example/project/pull/3"),
    )
    diagnose = [
        "resolve-token",
        "--project",
        str(tmp_path),
        "--token",
        "frontend/TKN003/TOKEN.md",
    ]
    assert main(diagnose) == 0
    assert main([*diagnose, "--approve", "--github-user", "test-user"]) == 1
    token_state = json.loads(
        (tmp_path / ".ai" / "token-runs" / "TKN003" / "state.json").read_text()
    )
    assert token_state["status"] == "blocked"
    assert token_state["attempts"] == 3
    assert main([*diagnose, "--approve", "--github-user", "test-user"]) == 1
    resumed_state = json.loads(
        (tmp_path / ".ai" / "token-runs" / "TKN003" / "state.json").read_text()
    )
    assert resumed_state["unverified_changed_paths"] == ["apps/backend/unsafe.py"]


def test_init_inspect_reconcile_plan(tmp_path: Path, capsys: object) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "PRD.md").write_text("# Authentication\n\n- AUTH-001 User can register.\n")
    assert (
        main(
            [
                "init",
                "--project",
                str(tmp_path),
                "--prd",
                "docs/PRD.md",
                "--frontend",
                "nextjs",
                "--backend",
                "django-drf",
            ]
        )
        == 0
    )
    assert main(["inspect", "--project", str(tmp_path), "--deep"]) == 0
    assert main(["reconcile", "--project", str(tmp_path)]) == 0
    assert main(["plan", "--project", str(tmp_path), "--remaining"]) == 0
    queue = json.loads((tmp_path / ".ai" / "task-queue.json").read_text())
    assert queue["tasks"][0]["requirement_ids"] == ["AUTH-001"]
    assert not (tmp_path / "apps").exists()


def test_prd_parser_prefers_stable_explicit_ids_over_descriptive_bullets(
    tmp_path: Path,
) -> None:
    prd = tmp_path / "PRD.md"
    prd.write_text(
        "# Product\n\n"
        "## Goals and non-goals\n\n"
        "- Keep the workflow easy to operate.\n"
        "## Functional requirements\n\n"
        "- FR-001 A user can create a task.\n"
        "- FR-002 A user can complete a task.\n"
        "## Risks\n\n"
        "- Database connectivity could fail.\n"
    )

    assert [item["requirement_id"] for item in parse_prd(prd)] == ["FR-001", "FR-002"]


def test_clean_state_requires_confirmation(tmp_path: Path) -> None:
    (tmp_path / ".ai").mkdir()
    assert main(["clean-state", "--project", str(tmp_path)]) == 1
    assert (tmp_path / ".ai").exists()


def test_control_plane_is_fully_connected() -> None:
    report = validate_control_plane()
    assert report["valid"] is True
    assert report["phases"] == 11
    assert report["nodes"] == 53
    assert report["agentic_nodes"] == 38
    assert report["execution_groups"][2:7] == [
        ["backend"],
        ["design"],
        ["frontend"],
        ["mobile"],
        ["desktop"],
    ]


def test_scheduler_unlocks_only_the_next_sequential_phase() -> None:
    assert ready_phases(set(), set()) == ["bootstrap"]
    assert ready_phases({"bootstrap"}, set()) == ["requirements"]
    completed = {"bootstrap", "requirements"}
    assert ready_phases(completed, set()) == ["backend"]
    assert ready_phases(completed | {"backend"}, set()) == ["design"]
    assert ready_phases(completed | {"backend", "design"}, set()) == ["frontend"]
    assert ready_phases(completed | {"backend", "design", "frontend"}, set()) == ["mobile"]
    assert ready_phases(
        completed | {"backend", "design", "frontend", "mobile"}, set()
    ) == ["desktop"]


def test_cache_key_changes_only_when_declared_inputs_change(tmp_path: Path) -> None:
    source = tmp_path / "requirements.json"
    source.write_text("one")
    first = node_cache_key(tmp_path, "requirements/plan", ["requirements.json"])
    (tmp_path / "unrelated.txt").write_text("ignored")
    assert node_cache_key(tmp_path, "requirements/plan", ["requirements.json"]) == first
    source.write_text("two")
    assert node_cache_key(tmp_path, "requirements/plan", ["requirements.json"]) != first


def test_one_shot_dry_run_creates_safe_branch_without_application_code(
    tmp_path: Path, capsys: object
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "PRD.md").write_text("# Account\n\n- ACC-001 User can view an account.\n")
    assert (
        main(
            [
                "one-shot",
                "--project",
                str(tmp_path),
                "--prd",
                "docs/PRD.md",
                "--frontend",
                "react",
                "--backend",
                "fastapi",
                "--github-user",
                "Test User",
                "--branch-feature",
                "Account Build",
            ]
        )
        == 0
    )
    code, branch = run_git(tmp_path, "branch", "--show-current")
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert code == 0 and branch == "ai/test-user/account-build"
    assert state["completed_phases"] == ["bootstrap"]
    assert not (tmp_path / "apps").exists()


@pytest.mark.parametrize(
    ("files", "mode", "action"),
    [
        (
            {"page.html": "<!doctype html><title>Account</title>"},
            "html_supplied",
            "validate_and_approve_supplied_html",
        ),
        (
            {"page.png": b"\x89PNG\r\n\x1a\n"},
            "screenshot_supplied",
            "generate_html_from_visual_evidence_and_prd",
        ),
        ({}, "prd_only", "generate_html_from_prd"),
        (
            {
                "page.html": "<!doctype html><title>Account</title>",
                "page.png": b"\x89PNG\r\n\x1a\n",
            },
            "html_supplied",
            "validate_and_approve_supplied_html",
        ),
    ],
)
def test_design_input_routing_is_deterministic(
    tmp_path: Path, files: dict[str, str | bytes], mode: str, action: str
) -> None:
    source = tmp_path / "HTML" / "source"
    source.mkdir(parents=True)
    for name, content in files.items():
        path = source / name
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content)
    report = classify_design_inputs(tmp_path)
    assert report["mode"] == mode
    assert report["required_action"] == action
    assert json.loads((tmp_path / ".ai" / "design-inputs.json").read_text())["mode"] == mode


def _initialize_design_sync_target(project: Path, frontend: str = "react") -> None:
    (project / "PRD.md").write_text(
        "# Product\n\n"
        f"Frontend framework: {'React' if frontend == 'react' else 'Next.js'}\n"
        "Backend framework: FastAPI\n"
        "RAG: Not required\n"
        "Web scraping: Not required\n"
    )
    StateStore(project).create(
        project_id="design-sync",
        mode="new",
        frontend=frontend,
        backend="fastapi",
        baseline=None,
        branch=None,
        assumptions=["PRD source: PRD.md"],
    )
    approved = project / "HTML" / "approved" / "index.html"
    approved.parent.mkdir(parents=True)
    approved.write_text("<!doctype html><title>Approved account</title>")
    application = project / "apps" / "frontend"
    application.mkdir(parents=True)
    (application / "existing.tsx").write_text("export const Existing = true\n")


def test_sync_design_repairs_and_independently_verifies_frontend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _initialize_design_sync_target(tmp_path)
    calls: list[str] = []

    def fake_design_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        del adapter
        if prompt.startswith("Compare and repair"):
            calls.append("resolver")
            changed = project / "apps" / "frontend" / "design.css"
            changed.write_text(".account { display: grid; }\n")
            _write_design_fidelity_evidence(
                project,
                prompt,
                "frontend",
                changed_paths=["apps/frontend/design.css"],
            )
        else:
            calls.append("verifier")
            _write_design_fidelity_verification(
                project,
                prompt,
                "frontend",
                changed_paths=["apps/frontend/design.css"],
            )
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.execution._run_adapter", fake_design_agent)
    assert main(["sync-design", "--project", str(tmp_path)]) == 0
    assert calls == ["resolver", "verifier"]
    selection = json.loads((tmp_path / ".ai" / "selected-packs.json").read_text())
    assert {item["name"] for item in selection["selected_packs"]} == {
        "base",
        "fastapi",
        "reactjs",
    }
    assert validate_design_fidelity_evidence(tmp_path, "frontend", "react")["verified"] is True


def test_design_verification_ignores_its_own_evidence_paths(
    tmp_path: Path,
) -> None:
    _initialize_design_sync_target(tmp_path)
    application_changes = ["apps/frontend/design.css"]
    _write_design_fidelity_evidence(
        tmp_path,
        "Target/framework: frontend/react",
        "frontend",
        changed_paths=[
            *application_changes,
            ".ai/evidence/design-fidelity/frontend/manifest.json",
            ".ai/evidence/design-fidelity/frontend/repair-plan.md",
            ".ai/evidence/design-fidelity/frontend/comparison.json",
        ],
    )
    _write_design_fidelity_verification(
        tmp_path,
        "Target/framework: frontend/react",
        "frontend",
        changed_paths=application_changes,
    )

    assert validate_design_fidelity_evidence(tmp_path, "frontend", "react")["verified"] is True


def test_sync_design_check_only_reports_drift_without_editing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _initialize_design_sync_target(tmp_path, "nextjs")
    application_before = (tmp_path / "apps" / "frontend" / "existing.tsx").read_text()

    def fake_comparison(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        del adapter
        assert prompt.startswith("Compare and do not repair")
        _write_design_fidelity_evidence(
            project,
            prompt,
            "frontend",
            aligned=False,
            mode="check-only",
        )
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.execution._run_adapter", fake_comparison)
    assert main(["sync-design", "--project", str(tmp_path), "--check-only"]) == 2
    assert (tmp_path / "apps" / "frontend" / "existing.tsx").read_text() == application_before
    comparison = json.loads(
        (
            tmp_path / ".ai" / "evidence" / "design-fidelity" / "frontend" / "comparison.json"
        ).read_text()
    )
    assert comparison["aligned"] is False
    assert comparison["findings"][0]["severity"] == "major"


def test_sync_design_rejects_repair_scope_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _initialize_design_sync_target(tmp_path)

    def unsafe_design_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        del adapter, prompt
        unsafe = project / "apps" / "backend" / "unsafe.py"
        unsafe.parent.mkdir(parents=True)
        unsafe.write_text("unsafe\n")
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.execution._run_adapter", unsafe_design_agent)
    assert main(["sync-design", "--project", str(tmp_path)]) == 1


def test_design_fidelity_rejects_tampered_metrics_and_diff(tmp_path: Path) -> None:
    _initialize_design_sync_target(tmp_path)
    prompt = "Target/framework: frontend/react"
    _write_design_fidelity_evidence(tmp_path, prompt, "frontend")
    manifest_path = tmp_path / ".ai" / "evidence" / "design-fidelity" / "frontend" / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    first = manifest["cases"][0]
    metrics_path = tmp_path / first["metrics"]
    original_metrics = metrics_path.read_text()
    metrics = json.loads(original_metrics)
    metrics["different_pixels"] = 1
    metrics_path.write_text(json.dumps(metrics))
    with pytest.raises(RuntimeError, match="metrics are stale or tampered"):
        validate_design_fidelity_comparison(tmp_path, "frontend", "react")

    metrics_path.write_text(original_metrics)
    diff_path = tmp_path / first["diff_image"]
    Image.new("RGBA", (240, 320), (255, 0, 0, 255)).save(diff_path)
    with pytest.raises(RuntimeError, match="diff image is stale or tampered"):
        validate_design_fidelity_comparison(tmp_path, "frontend", "react")

    baseline_path = tmp_path / first["baseline_image"]
    rendered_path = tmp_path / first["rendered_image"]
    with Image.open(rendered_path) as source:
        changed = source.convert("RGBA")
    changed.putpixel((0, 0), (255, 255, 255, 255))
    changed.save(rendered_path)
    failed_metrics = compare_pixels(baseline_path, rendered_path, diff_path=diff_path)
    metrics_path.write_text(json.dumps(failed_metrics))
    with pytest.raises(RuntimeError, match="aligned design comparison has failed pixel cases"):
        validate_design_fidelity_comparison(tmp_path, "frontend", "react")


def test_design_fidelity_requires_every_target_html_baseline(tmp_path: Path) -> None:
    _initialize_design_sync_target(tmp_path)
    extra = tmp_path / "HTML" / "approved" / "web--details.html"
    extra.write_text("<!doctype html><title>Approved details</title>")
    _write_design_fidelity_evidence(tmp_path, "Target/framework: frontend/react", "frontend")

    comparison = tmp_path / ".ai" / "evidence" / "design-fidelity" / "frontend" / "comparison.json"
    assert _artifact_ok(comparison, "design-comparison-aligned") is False
    with pytest.raises(RuntimeError, match="do not cover approved HTML"):
        validate_design_fidelity_comparison(tmp_path, "frontend", "react")


def test_design_comparison_gate_rejects_unaligned_evidence(tmp_path: Path) -> None:
    _initialize_design_sync_target(tmp_path)
    prompt = "Target/framework: frontend/react"
    _write_design_fidelity_evidence(tmp_path, prompt, "frontend")
    comparison = tmp_path / ".ai" / "evidence" / "design-fidelity" / "frontend" / "comparison.json"
    assert _artifact_ok(comparison, "design-comparison-aligned") is True

    _write_design_fidelity_evidence(tmp_path, prompt, "frontend", aligned=False)
    assert _artifact_ok(comparison, "design-comparison-aligned") is False


def test_design_comparison_rejects_runtime_approved_html_injection(tmp_path: Path) -> None:
    _initialize_design_sync_target(tmp_path)
    prompt = "Target/framework: frontend/react"
    _write_design_fidelity_evidence(tmp_path, prompt, "frontend")
    unsafe = tmp_path / "apps" / "frontend" / "src" / "Unsafe.tsx"
    unsafe.parent.mkdir(parents=True)
    unsafe.write_text(
        'import approved from "../../../../HTML/approved/index.html?raw";\n'
        "export const Unsafe = () => <div dangerouslySetInnerHTML={{__html: approved}} />;\n"
    )

    comparison = tmp_path / ".ai" / "evidence" / "design-fidelity" / "frontend" / "comparison.json"
    assert _artifact_ok(comparison, "design-comparison-aligned") is False
    with pytest.raises(RuntimeError, match="runtime imports approved HTML"):
        validate_design_fidelity_comparison(tmp_path, "frontend", "react")


def _capture_html(title: str) -> str:
    return (
        '<!doctype html><html data-design-state="success"><head>'
        f'<title>{title}</title></head><body>'
        f'<main data-design-screen-state="success"><h1>{title}</h1></main></body></html>'
    )


def _fake_agent(
    project: Path, adapter: str, prompt: str, *, timeout_seconds: int | None = None,
) -> dict[str, object]:
    del adapter
    del timeout_seconds
    phase, node = re.search(r"Phase/node: ([a-z-]+)/([a-z-]+)", prompt).groups()  # type: ignore[union-attr]
    output = re.search(r"Required output: (.+)", prompt).group(1)  # type: ignore[union-attr]
    bundle_path = re.search(r"Bounded context bundle: (.+)", prompt).group(1)  # type: ignore[union-attr]
    task_contract = json.loads(Path(bundle_path).read_text())["task_contract"]
    output = output.replace("{feature_id}", task_contract["feature_id"])
    path = project / output
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {"phase": phase, "node": node}
    frameworks = json.loads((project / ".ai" / "state.json").read_text()).get("frameworks", {})
    if node == "prepare-client-foundation":
        app = project / "apps" / phase
        if phase in {"frontend", "mobile"}:
            _create_pack_structure(project, prompt)
        if phase != "desktop" or frameworks.get("desktop") == "pyside6":
            app.mkdir(parents=True, exist_ok=True)
        if phase == "frontend":
            (app / "package.json").write_text(json.dumps({
                "scripts": {"build": "true", "test": "true", "lint": "true"}
            }))
            (app / "index.tsx").write_text("export const App = () => null\n")
        elif phase == "mobile":
            (app / "lib").mkdir(exist_ok=True)
            (app / "pubspec.yaml").write_text("name: pilot\n")
            (app / "lib/main.dart").write_text("void main() {}\n")
        elif phase == "desktop" and frameworks.get("desktop") == "pyside6":
            module = app / "src" / "animations"
            module.mkdir(parents=True, exist_ok=True)
            (module / "__init__.py").write_text("")
            (module / "__main__.py").write_text("def main():\n    return 0\n")
            for package in ("domain", "services", "ui", "resources"):
                (module / package).mkdir()
            (app / "pyproject.toml").write_text(
                "[project]\nname='desktop-pet'\nversion='0.1.0'\n"
                "[project.gui-scripts]\ndesktop-pet='animations.__main__:main'\n"
            )
        if phase == "desktop" and frameworks.get("python_package", "unknown") != "unknown":
            package = project / "packages" / "python"
            module = package / "src" / "tools"
            module.mkdir(parents=True, exist_ok=True)
            (module / "__init__.py").write_text("def run():\n    return 0\n")
            mode = frameworks["python_package"]
            scripts = (
                "[project.scripts]\nworkflow-tools='tools:run'\n"
                if mode in {"cli", "both"} else ""
            )
            (package / "pyproject.toml").write_text(
                "[project]\nname='workflow-tools'\nversion='0.1.0'\n" + scripts
            )
        if phase in {"frontend", "mobile"}:
            client = project / "packages/api-client"
            client.mkdir(parents=True, exist_ok=True)
            (client / ("client.dart" if phase == "mobile" else "client.ts")).write_text(
                "// fixture\n"
            )
            api = project / "docs/api/openapi.json"
            api.parent.mkdir(parents=True, exist_ok=True)
            if not api.is_file():
                api.write_text(json.dumps({"openapi": "3.1.0"}))
        payload["checks"] = [{"name": "fixture-foundation", "status": "passed"}]
    if node.startswith("verify-") or "verification" in node or node == "security-review":
        payload["verified"] = True
    if node == "security-review":
        payload["unresolved_critical"] = False
    if output == ".ai/task-queue.json":
        pass
    elif output.endswith(".json"):
        path.write_text(json.dumps(payload))
    else:
        path.write_text(f"# {phase} {node}\n")

    if phase == "design" and node == "establish-html-baseline":
        generated = project / "HTML" / "generated" / "index.html"
        generated.parent.mkdir(parents=True, exist_ok=True)
        generated.write_text(_capture_html("Approved account"))
    if phase == "design" and node == "verify-html-baseline":
        generated = project / "HTML" / "generated"
        output_hashes = {
            file.relative_to(project).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
            for file in sorted(generated.rglob("*"))
            if file.is_file()
        }
        checks = path.parent / "source-checks.json"
        checks.write_text(
            json.dumps(
                {
                    "approved": True,
                    "exit_code": 0,
                    "checks": [{"name": "source", "status": "passed"}],
                    "output_hashes": output_hashes,
                }
            )
        )
        payload["approved"] = True
        payload["output_hashes"] = output_hashes
        path.write_text(json.dumps(payload))
    if phase in {"frontend", "mobile", "desktop"} and node == "scaffold-target-monorepo":
        contract_path = Path(__file__).resolve().parents[1] / "config" / "target-monorepo.json"
        contract = json.loads(contract_path.read_text())
        for relative in contract["required_files"]:
            root_file = project / relative
            root_file.parent.mkdir(parents=True, exist_ok=True)
            root_file.write_text(f"pilot root artifact: {relative}\n")
        for relative in contract["required_directories"]:
            (project / relative).mkdir(parents=True, exist_ok=True)
    if phase in {"frontend", "mobile", "desktop"} and node in {
        "implement-frontend-slices",
        "implement-mobile-slices",
        "implement-desktop-slices",
    }:
        if phase != "desktop" or frameworks.get("desktop") == "pyside6":
            _create_pack_structure(project, prompt)
        if phase == "desktop" and frameworks.get("python_package", "unknown") != "unknown":
            _create_pack_structure(project, prompt, "python-package-structure.json")
        commands = {
            group: [{"argv": ["true"], "cwd": "."}]
            for group in (
                "frontend",
                "mobile",
                "desktop",
                "backend",
                "generate-client",
                "contract",
                "integration",
                "e2e",
            )
        }
        manifest = project / ".ai" / "test-commands.json"
        manifest.write_text(json.dumps({"version": 1, "commands": commands}))
    if phase in {"frontend", "mobile"} and node.startswith("sync-"):
        _write_design_fidelity_evidence(project, prompt, phase)
    if phase in {"frontend", "mobile"} and node == f"verify-{phase}":
        _write_design_fidelity_verification(project, prompt, phase)
        _write_client_integration_evidence(project, phase)
    if phase == "backend" and node == "implement-backend-slices":
        _create_pack_structure(project, prompt)
        openapi = project / "docs" / "api" / "openapi.json"
        openapi.parent.mkdir(parents=True, exist_ok=True)
        if not openapi.is_file():
            openapi.write_text(json.dumps({"openapi": "3.1.0"}))
        commands = {
            group: [{"argv": ["true"], "cwd": "."}]
            for group in (
                "frontend",
                "mobile",
                "backend",
                "generate-client",
                "contract",
                "integration",
                "e2e",
            )
        }
        manifest = project / ".ai" / "test-commands.json"
        manifest.write_text(json.dumps({"version": 1, "commands": commands}))
    if phase == "backend" and node == "verify-backend":
        _write_database_evidence(project, prompt)
        _write_backend_evidence(project, prompt)
    if phase == "deployment" and node == "generate-deployment-assets":
        _create_pack_structure(project, prompt)
    if phase == "deployment" and node == "generate-cicd-pipeline":
        _create_pack_structure(project, prompt)
    if phase == "deployment" and node == "verify-cicd-pipeline":
        prd = (project / "PRD.md").read_text()
        ci_provider = "gitlab-ci" if "CI/CD provider: GitLab CI" in prd else "github-actions"
        path.write_text(
            json.dumps(
                {
                    "provider": ci_provider,
                    "verified": True,
                    "checks": [
                        {"name": f"ci-check-{index}", "passed": True, "evidence": "verified"}
                        for index in range(5)
                    ],
                    "unresolved_critical": [],
                    "checked_at": "2026-08-16T00:00:00Z",
                }
            )
        )
    if phase == "deployment" and node == "verify-deployment-assets":
        checks = [
            {"name": name, "passed": True, "evidence": f"pilot {name}"}
            for name in (
                "format",
                "validate",
                "security",
                "identity",
                "supply-chain",
                "migration",
                "rollback",
                "recovery",
            )
        ]
        path.write_text(
            json.dumps(
                {
                    "provider": "aws",
                    "verified": True,
                    "generation_cloud_mutation": False,
                    "checks": checks,
                    "unresolved_critical": [],
                    "artifact_policy": "build-once-promote-digest",
                    "production_approval": "protected-environment-required",
                    "checked_at": "2026-08-16T00:00:00Z",
                }
            )
        )
    if phase == "integration" and node == "connect-feature-slices":
        client = project / "packages" / "api-client" / "index.ts"
        client.parent.mkdir(parents=True, exist_ok=True)
        client.write_text("export type ApiClient = unknown\n")
    return {"returncode": 0, "stdout_tail": "pilot agent complete", "stderr_tail": ""}


def _prompt_framework(prompt: str) -> str:
    selected = re.search(r"Selected framework pack: (.+)", prompt)
    if selected:
        contract = json.loads(
            (Path(selected.group(1)) / "rules" / "project-structure.json").read_text()
        )
        return str(contract["framework"])
    direct = re.search(r"Target/framework: [a-z]+/([a-z]+)", prompt)
    assert direct
    return direct.group(1)


def _design_cases(project: Path, target: str) -> list[dict[str, object]]:
    configurations = (
        [
            ("MOBILE", "web", "mobile", 240, 320),
            ("TABLET", "web", "tablet", 320, 400),
            ("DESKTOP", "web", "desktop", 480, 320),
        ]
        if target == "frontend"
        else [
            ("ANDROID", "android", "small-phone", 240, 320),
            ("IOS", "ios", "large-phone", 260, 360),
        ]
    )
    cases: list[dict[str, object]] = []
    for suffix, platform, name, width, height in configurations:
        directory = project / ".ai" / "evidence" / "design-fidelity" / target / "captures"
        directory.mkdir(parents=True, exist_ok=True)
        baseline = directory / f"{suffix.lower()}-baseline.png"
        rendered = directory / f"{suffix.lower()}-rendered.png"
        difference = directory / f"{suffix.lower()}-diff.png"
        metrics_path = directory / f"{suffix.lower()}-metrics.json"
        Image.new("RGBA", (width, height), (18, 36, 54, 255)).save(baseline)
        Image.new("RGBA", (width, height), (18, 36, 54, 255)).save(rendered)
        metrics = compare_pixels(baseline, rendered, diff_path=difference)
        metrics_path.write_text(json.dumps(metrics))
        cases.append(
            {
                "id": f"DF-CASE-{suffix}",
                "route": "/account",
                "state": "success",
                "platform": platform,
                "viewport": {
                    "name": name,
                    "width": width,
                    "height": height,
                    "device_scale_factor": 1,
                },
                "baseline_html": "HTML/approved/index.html",
                "baseline_image": baseline.relative_to(project).as_posix(),
                "rendered_image": rendered.relative_to(project).as_posix(),
                "diff_image": difference.relative_to(project).as_posix(),
                "metrics": metrics_path.relative_to(project).as_posix(),
                "channel_tolerance": 0,
                "max_changed_ratio": 0,
                "masks": [],
            }
        )
    return cases


def _write_design_fidelity_evidence(
    project: Path,
    prompt: str,
    target: str,
    *,
    changed_paths: list[str] | None = None,
    aligned: bool = True,
    mode: str = "repair",
) -> None:
    framework = _prompt_framework(prompt)
    baseline_hash, baseline_files = approved_baseline(project)
    root = project / ".ai" / "evidence" / "design-fidelity" / target
    root.mkdir(parents=True, exist_ok=True)
    cases = _design_cases(project, target)
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "target": target,
                "framework": framework,
                "baseline_sha256": baseline_hash,
                "baseline_files": baseline_files,
                "cases": cases,
                "generated_at": "2026-08-18T00:00:00Z",
            }
        )
    )
    findings = (
        []
        if aligned
        else [
            {
                "id": "DF-001",
                "case_id": cases[0]["id"],
                "severity": "major",
                "category": "layout",
                "expected": "Approved account layout",
                "actual": "Rendered account layout differs",
                "requirement_ids": ["ACC-001"],
                "affected_paths": [f"apps/{target}/design"],
                "evidence": [cases[0]["diff_image"]],
            }
        ]
    )
    (root / "comparison.json").write_text(
        json.dumps(
            {
                "version": 1,
                "target": target,
                "framework": framework,
                "baseline_sha256": baseline_hash,
                "mode": mode,
                "aligned": aligned,
                "findings": findings,
                "accepted_differences": [],
                "changed_paths": changed_paths or [],
                "summary": (
                    "Application design matches approved HTML"
                    if aligned
                    else "Meaningful application design drift was found"
                ),
                "verified": aligned,
                "checked_at": "2026-08-18T00:00:00Z",
            }
        )
    )
    (root / "repair-plan.md").write_text("# Design repair plan\n\nNo repair required.\n")


def _write_design_fidelity_verification(
    project: Path,
    prompt: str,
    target: str,
    *,
    changed_paths: list[str] | None = None,
) -> None:
    framework = _prompt_framework(prompt)
    root = project / ".ai" / "evidence" / "design-fidelity" / target
    manifest = json.loads((root / "manifest.json").read_text())
    check_names = (
        ["render", "pixel", "visual", "responsive", "accessibility", "focused-tests", "build"]
        if target == "frontend"
        else [
            "golden",
            "pixel",
            "visual",
            "responsive",
            "accessibility",
            "focused-tests",
            "analysis",
        ]
    )
    (root / "verification.json").write_text(
        json.dumps(
            {
                "version": 1,
                "target": target,
                "framework": framework,
                "baseline_sha256": manifest["baseline_sha256"],
                "resolver_agent": "design-fidelity-resolver",
                "verifier_agent": f"{framework}-independent-verifier",
                "case_ids": [case["id"] for case in manifest["cases"]],
                "changed_paths": changed_paths or [],
                "checks": [
                    {"name": name, "argv": ["true"], "cwd": f"apps/{target}", "exit_code": 0}
                    for name in check_names
                ],
                "unresolved_findings": [],
                "baseline_changed": False,
                "verified": True,
                "checked_at": "2026-08-18T00:00:00Z",
            }
        )
    )


def _create_pack_structure(
    project: Path, prompt: str, contract_name: str = "project-structure.json"
) -> None:
    pack_text = re.search(r"Selected framework pack: (.+)", prompt).group(1)  # type: ignore[union-attr]
    contract = json.loads((Path(pack_text) / "rules" / contract_name).read_text())
    target = project / contract["target_root"]
    directories = set(contract.get("required_directories", []))
    for relative in contract["required_paths"]:
        path = target / relative
        if relative in directories:
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_text(f"pilot {contract['framework']} artifact\n")
    for relative, values in contract.get("required_text", {}).items():
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(values) + "\n")
    providers = contract.get("ci_provider_paths", {})
    if providers:
        prd_text = (project / "PRD.md").read_text() if (project / "PRD.md").is_file() else ""
        provider = "gitlab-ci" if "CI/CD provider: GitLab CI" in prd_text else "github-actions"
        for relative in providers[provider]:
            path = target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            values = contract.get("ci_provider_required_text", {}).get(provider, {}).get(relative)
            current = path.read_text() if path.is_file() else ""
            missing = [value for value in (values or []) if value not in current]
            content = current + "".join(f"{value}\n" for value in missing)
            path.write_text(content or "pilot pipeline\n")
    path_sets = contract.get("required_path_sets", [])
    for path_set in path_sets:
        for relative in path_set["alternatives"][0]:
            path = target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"pilot {contract['framework']} locked dependency artifact\n")
    pattern = contract.get("domain_path_pattern")
    if isinstance(pattern, str) and contract.get("minimum_domain_instances", 0) > 0:
        generated_name = "accounts" if (project / "PRD.md").is_file() else "sample"
        domain = target / pattern.replace("<domain>", generated_name)
        domain_directories = set(contract.get("required_domain_directories", []))
        for relative in contract.get("required_domain_paths", []):
            path = domain / relative
            if relative in domain_directories:
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"pilot {contract['framework']} domain artifact\n")


def _write_database_evidence(project: Path, prompt: str) -> None:
    pack_text = re.search(r"Selected framework pack: (.+)", prompt).group(1)  # type: ignore[union-attr]
    contract = json.loads((Path(pack_text) / "rules" / "project-structure.json").read_text())
    check_names = (
        "connection",
        "migrate-empty",
        "migration-head",
        "migration-drift",
        "migrate-second",
        "schema",
        "queries",
    )
    evidence = {
        "version": 1,
        "framework": contract["framework"],
        "database": "postgresql",
        "connection": {"passed": True, "server_version": "pilot", "readiness_passed": True},
        "migrations": {
            "passed": True,
            "empty_database_upgrade": True,
            "at_head": True,
            "drift_free": True,
            "second_upgrade_noop": True,
        },
        "schema": {
            "passed": True,
            "tables": ["sample"],
            "constraints_checked": True,
            "indexes_checked": True,
        },
        "queries": {"passed": True, "reviewed_hot_paths": 1, "query_budget_tests": True},
        "checks": [
            {"name": name, "argv": ["true"], "cwd": "apps/backend", "exit_code": 0}
            for name in check_names
        ],
        "verified": True,
    }
    path = project / ".ai" / "evidence" / "database-verification.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence))


def _write_backend_evidence(project: Path, prompt: str) -> None:
    pack_text = re.search(r"Selected framework pack: (.+)", prompt).group(1)  # type: ignore[union-attr]
    contract = json.loads((Path(pack_text) / "rules" / "project-structure.json").read_text())
    check_names = (
        "import",
        "startup",
        "seed-data",
        "api-live",
        "api",
        "authorization",
        "transactions",
        "openapi",
        "security",
        "client-journey-contract",
    )
    evidence = {
        "version": 1,
        "framework": contract["framework"],
        "runtime": {
            "import_passed": True,
            "startup_passed": True,
            "readiness_passed": True,
        },
        "api": {
            "contract_passed": True,
            "live_http_passed": True,
            "database_round_trip_passed": True,
            "success_and_negative_passed": True,
            "authorization_passed": True,
        },
        "test_data": {
            "dataset_version": "synthetic-v1",
            "provenance": "deterministic-synthetic-seed",
            "records_created": 3,
            "cleanup_passed": True,
        },
        "transactions": {"passed": True, "concurrency_cases": 1},
        "background_tasks": {"required": False},
        "openapi": {"passed": True},
        "security": {"passed": True},
        "client_journeys": [{
            "requirement_id": "FR-001",
            "action": "Read account",
            "operation_ids": ["getAccount"],
            "live_check": "auth-profile-live",
        }],
        "checks": [
            {"name": name, "argv": ["true"], "cwd": "apps/backend", "exit_code": 0}
            for name in check_names
        ],
        "verified": True,
    }
    path = project / ".ai" / "evidence" / "backend-verification.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence))
    openapi = project / "docs" / "api" / "openapi.json"
    openapi.parent.mkdir(parents=True, exist_ok=True)
    contract_payload = (
        json.loads(openapi.read_text()) if openapi.is_file() else {"openapi": "3.1.0"}
    )
    contract_payload.setdefault("paths", {})["/account"] = {
        "get": {"operationId": "getAccount"}
    }
    openapi.write_text(json.dumps(contract_payload))


def _write_client_integration_evidence(project: Path, phase: str) -> None:
    backend_path = project / ".ai" / "evidence" / "backend-verification.json"
    openapi_path = project / "docs" / "api" / "openapi.json"
    backend = json.loads(backend_path.read_text())
    evidence = {
        "version": 1,
        "phase": phase,
        "backend_framework": backend["framework"],
        "backend_evidence_sha256": hashlib.sha256(backend_path.read_bytes()).hexdigest(),
        "openapi_sha256": hashlib.sha256(openapi_path.read_bytes()).hexdigest(),
        "dataset_version": backend["test_data"]["dataset_version"],
        "runtime": {
            "backend_started": True,
            "backend_ready": True,
            "postgresql_ready": True,
        },
        "contract": {
            "generated_client_current": True,
            "openapi_drift_free": True,
            "runtime_validation_passed": True,
        },
        "journeys": {
            "authenticated": True,
            "success": True,
            "negative": True,
            "authorization": True,
            "persistence_round_trip": True,
            "error_mapping": True,
            "fixtures_disabled": True,
        },
        "commands": [
            {"argv": ["true"], "cwd": ".", "exit_code": 0},
            {"argv": ["true"], "cwd": ".", "exit_code": 0},
        ],
        "verified": True,
    }
    path = project / ".ai" / "evidence" / "client-integration" / f"{phase}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence))


@pytest.mark.parametrize(
    ("input_flag", "filename", "content", "expected_mode", "frontend", "backend"),
    [
        (
            "--html",
            "supplied.html",
            "<!doctype html><title>Supplied</title>",
            "html_supplied",
            "nextjs",
            "django-drf",
        ),
        (
            "--screenshot",
            "screen.png",
            b"\x89PNG\r\n\x1a\n",
            "screenshot_supplied",
            "react",
            "fastapi",
        ),
        (None, None, None, "prd_only", "nextjs", "fastapi"),
    ],
)
def test_complete_one_shot_pilot_for_each_design_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    input_flag: str | None,
    filename: str | None,
    content: str | bytes | None,
    expected_mode: str,
    frontend: str,
    backend: str,
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "PRD.md").write_text("# Account\n\n- ACC-001 User can view an account.\n")
    arguments = [
        "one-shot",
        "--project",
        str(tmp_path),
        "--prd",
        "docs/PRD.md",
        "--frontend",
        frontend,
        "--backend",
        backend,
        "--github-user",
        "test-user",
        "--branch-feature",
        "pilot",
        "--execute",
    ]
    if input_flag and filename and content is not None:
        supplied = tmp_path / filename
        supplied.write_bytes(content) if isinstance(content, bytes) else supplied.write_text(
            content
        )
        arguments.extend([input_flag, filename])
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    assert main(arguments) == 0
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    design = json.loads((tmp_path / ".ai" / "design-inputs.json").read_text())
    assert state["status"] == "complete"
    assert state["completed_phases"] == list(PHASES)
    assert design["mode"] == expected_mode
    assert (tmp_path / "HTML" / "approved" / "index.html").is_file()
    frontend_entry = "app/page.tsx" if frontend == "nextjs" else "src/main.tsx"
    backend_entry = "manage.py" if backend == "django-drf" else "app/main.py"
    assert (tmp_path / "apps" / "frontend" / frontend_entry).is_file()
    assert (tmp_path / "apps" / "backend" / backend_entry).is_file()
    assert (tmp_path / "packages" / "api-client" / "index.ts").is_file()


def test_stage_commands_build_backend_then_stop_at_design_and_html(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "PRD.md").write_text("# Account\n\n- ACC-001 User can view an account.\n")
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)

    arguments = [
        "start-design",
        "--project",
        str(tmp_path),
        "--github-user",
        "test-user",
        "--backend",
        "fastapi",
        "--adapter",
        "codex",
    ]
    assert main(arguments) == 0
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["completed_phases"] == ["bootstrap", "requirements", "backend"]
    assert (tmp_path / "HTML" / "design-specification.md").is_file()
    assert not (tmp_path / "HTML" / "approved" / "index.html").exists()
    assert (tmp_path / "apps" / "backend" / "app" / "main.py").is_file()
    assert not (tmp_path / "README.md").exists()
    assert issue_summary(tmp_path)["total_occurrences"] == 0
    assert "No unresolved build issues" in (tmp_path / ".ai" / "issues" / "REPORT.md").read_text()

    assert main(["start-generatehtml", "--project", str(tmp_path), "--adapter", "codex"]) == 0
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["completed_phases"] == ["bootstrap", "requirements", "backend", "design"]
    assert (tmp_path / "HTML" / "approved" / "index.html").is_file()
    assert (tmp_path / "apps" / "backend" / "app" / "main.py").is_file()
    assert not (tmp_path / "README.md").exists()


@pytest.mark.parametrize("contradictory_recovery", [False, True])
@pytest.mark.parametrize("action_field", ["repair", "next_action", "recommendation"])
def test_html_verification_routes_findings_through_bounded_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contradictory_recovery: bool,
    action_field: str,
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Collections\n\nBackend framework: FastAPI\n\n"
        "- COL-001 User can select multiple collections.\n"
    )
    calls: list[str] = []
    repaired = False

    def repairing_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        nonlocal repaired
        node = re.search(r"Phase/node: [a-z-]+/([a-z-]+)", prompt).group(1)  # type: ignore[union-attr]
        calls.append(node)
        if node == "verify-html-baseline":
            assert "aggregate the complete affected-file set" in prompt
            bundle_match = re.search(r"Bounded context bundle: (.+)", prompt)
            assert bundle_match
            verifier_bundle = json.loads(Path(bundle_match.group(1)).read_text())
            selected = {item["path"] for item in verifier_bundle["selected_files"]}
            assert "PRD.md" in selected
            required = {
                item["path"] for item in verifier_bundle["required_reference_files"]
            }
            assert "PRD.md" in required
            assert "HTML/design-specification.md" in selected
            assert ".ai/evidence/design/baseline.json" in selected
        if node == "verify-html-baseline" and not repaired:
            output = re.search(r"Required output: (.+)", prompt).group(1)  # type: ignore[union-attr]
            evidence = project / output
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text(
                json.dumps(
                    {
                        "verified": False,
                        "findings": [
                            {
                                "path": "HTML/generated/index.html",
                                "message": "Multiple-collection selection is missing.",
                                action_field: "Add multiple owned-collection selection controls.",
                            }
                        ],
                        "recovery": {
                            "classification": "actionable_baseline_findings",
                            "retryable_without_new_evidence": not contradictory_recovery,
                        },
                    }
                )
            )
            return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}
        if node == "repair-html-baseline":
            assert ".ai/evidence/design/verification.json" in prompt
            bundle_match = re.search(r"Bounded context bundle: (.+)", prompt)
            assert bundle_match
            bundle = json.loads(Path(bundle_match.group(1)).read_text())
            selected = {item["path"] for item in bundle["selected_files"]}
            assert ".ai/evidence/design/verification.json" in selected
            assert "HTML/generated/index.html" in selected
            repaired = True
        return _fake_agent(project, adapter, prompt)

    monkeypatch.setattr("ai_workflow.execution._run_adapter", repairing_agent)
    assert (
        main(
            [
                "start-generatehtml",
                "--project",
                str(tmp_path),
                "--github-user",
                "test-user",
                "--adapter",
                "codex",
            ]
        )
        == 0
    )
    relevant = [node for node in calls if node in {"verify-html-baseline", "repair-html-baseline"}]
    assert relevant == [
        "verify-html-baseline",
        "repair-html-baseline",
        "verify-html-baseline",
    ]
    assert json.loads((tmp_path / ".ai/path-leases.json").read_text())["leases"] == []
    issues = issue_summary(tmp_path)
    assert issues["total_occurrences"] == 1
    assert issues["resolved"] == 1
    assert issues["unresolved"] == 0


def test_html_responsive_failure_repairs_within_same_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nBackend framework: FastAPI\n\n- ACC-010 Responsive account.\n"
    )
    calls: list[str] = []

    def agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        node = re.search(r"Phase/node: [a-z-]+/([a-z-]+)", prompt).group(1)  # type: ignore[union-attr]
        calls.append(node)
        if node == "verify-html-baseline" and calls.count(node) == 1:
            output = re.search(r"Required output: (.+)", prompt).group(1)  # type: ignore[union-attr]
            path = project / output
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                "feature_id": "design-verify-html-baseline-phase",
                "requirement_ids": ["ACC-010"],
                "changed_files": [output],
                "checks": [{"name": "responsive-layout", "status": "failed"}],
                "reviews": [{"type": "responsive_layout", "status": "failed"}],
                "findings": [{"class": "compact_horizontal_overflow", "paths": [
                    "HTML/generated/index.html", "HTML/check_baseline.py",
                ]}],
                "recovery": {
                    "classification": "responsive_layout_defect",
                    "retryable_without_new_evidence": True,
                    "next_action": "Repair the shared compact layout and checker.",
                },
                "verified": False,
                "approved": False,
            }))
            return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}
        if node == "repair-html-baseline":
            assert "regression guard" in prompt
        return _fake_agent_with_html_checks(project, adapter, prompt)

    monkeypatch.setattr("ai_workflow.execution._run_adapter", agent)
    assert main([
        "start-generatehtml", "--project", str(tmp_path),
        "--github-user", "test-user", "--adapter", "codex",
    ]) == 0
    relevant = [node for node in calls if node in {"verify-html-baseline", "repair-html-baseline"}]
    assert relevant == ["verify-html-baseline", "repair-html-baseline", "verify-html-baseline"]
    assert (tmp_path / "HTML/approved/index.html").is_file()


def test_html_state_gallery_is_repaired_before_approval_in_same_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nBackend framework: FastAPI\n\n- ACC-010 View account states.\n"
    )
    calls: list[str] = []

    def agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        node = re.search(r"Phase/node: [a-z-]+/([a-z-]+)", prompt).group(1)  # type: ignore[union-attr]
        calls.append(node)
        if node == "repair-html-baseline":
            assert "multiple visible UI states" in prompt
        result = _fake_agent(project, adapter, prompt)
        page = project / "HTML/generated/index.html"
        if node == "establish-html-baseline":
            page.write_text(
                '<html data-design-state="success"><body>'
                '<main data-design-screen-state="success">Ready</main>'
                '<main data-design-screen-state="error">Retry</main>'
                "</body></html>"
            )
        elif node == "repair-html-baseline":
            page.write_text(_capture_html("Account"))
        return result

    monkeypatch.setattr("ai_workflow.execution._run_adapter", agent)
    assert main([
        "start-generatehtml", "--project", str(tmp_path),
        "--github-user", "test-user", "--adapter", "codex",
    ]) == 0
    assert [node for node in calls if node in {
        "verify-html-baseline", "repair-html-baseline",
    }] == ["verify-html-baseline", "repair-html-baseline", "verify-html-baseline"]
    assert (tmp_path / "HTML/approved/index.html").read_text() == _capture_html("Account")


def test_source_checks_do_not_require_prior_independent_approval() -> None:
    checks = {
        "approved": False,
        "checks": [
            {"name": "responsive", "status": "passed", "exit_code": 0},
            {"name": "semantics", "status": "passed", "exit_code": 0},
        ],
    }
    assert _source_checks_passed(checks)
    checks["checks"][1]["status"] = "failed"
    assert not _source_checks_passed(checks)


def test_html_generation_approves_in_one_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nBackend framework: FastAPI\n\n- ACC-001 View account.\n"
    )
    verifications = []

    def agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        if "Phase/node: design/establish-html-baseline" in prompt:
            draft = project / "HTML/generated/index.html"
            draft.parent.mkdir(parents=True, exist_ok=True)
            draft.write_text(_capture_html("Account"))
            checks = project / ".ai/evidence/design/source-checks.json"
            checks.parent.mkdir(parents=True, exist_ok=True)
            checks.write_text(json.dumps({
                "status": "passed", "exit_code": 0,
                "output_hashes": {
                    "HTML/generated/index.html": hashlib.sha256(draft.read_bytes()).hexdigest()
                },
            }))
            (checks.parent / "baseline.json").write_text(json.dumps({"phase": "design"}))
            return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}
        if "Phase/node: design/verify-html-baseline" in prompt:
            assert not (project / "HTML/approved").exists()
            verifications.append(True)
        return _fake_agent(project, adapter, prompt)

    monkeypatch.setattr("ai_workflow.execution._run_adapter", agent)
    assert main([
        "start-generatehtml", "--project", str(tmp_path), "--github-user", "test-user"
    ]) == 0

    node_path = tmp_path / ".ai/node-state.json"
    nodes = json.loads(node_path.read_text())
    verifier = nodes["nodes"]["design/verify-html-baseline/phase"]
    promoted_inputs = [
        path for path in _node_input_files(tmp_path, "design", "verify-html-baseline")
        if path != ".ai/evidence/design/verification.json"
    ]
    before_promotion = [
        path.replace("HTML/approved/", "HTML/generated/")
        for path in promoted_inputs
        if path != ".ai/evidence/design/owner-approval.json"
    ]
    verifier["cache_key"] = node_cache_key(
        tmp_path, "design/verify-html-baseline/phase", before_promotion
    )
    verifier.pop("inputs", None)
    node_path.write_text(json.dumps(nodes))
    assert progress_snapshot(tmp_path, "design")["percent"] == 100
    backend_evidence = tmp_path / ".ai/evidence/backend-verification.json"
    backend_evidence.write_text('{"verified": true, "changed_contract": true}')
    assert progress_snapshot(tmp_path, "design")["percent"] == 100
    assert len(verifications) == 1
    assert (tmp_path / "HTML/approved/index.html").is_file()
    assert validate_html_approval(tmp_path)["approval_method"] == "independent HTML verification"
    (tmp_path / "PRD.md").write_text("# Changed requirements\n")
    assert progress_snapshot(tmp_path, "design")["percent"] < 100


@pytest.mark.parametrize("missing_verifier_checkpoint", [False, True])
def test_html_generation_recovers_verified_repair_without_regeneration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_verifier_checkpoint: bool,
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nBackend framework: FastAPI\n\n- ACC-001 View account.\n"
    )
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent_with_html_checks)
    assert main([
        "start-generatehtml", "--project", str(tmp_path), "--github-user", "test-user"
    ]) == 0

    generated = tmp_path / "HTML/generated/index.html"
    generated.write_text(_capture_html("Verifier repair"))
    digest = hashlib.sha256(generated.read_bytes()).hexdigest()
    evidence = tmp_path / ".ai/evidence/design"
    (evidence / "source-checks.json").write_text(json.dumps({
        "approved": True, "exit_code": 0,
        "checks": [{"name": "source", "status": "passed"}],
        "output_hashes": {"HTML/generated/index.html": digest},
    }))
    verification = json.loads((evidence / "verification.json").read_text())
    verification["verified"] = verification["approved"] = True
    verification["checked_at"] = "2099-01-01T00:00:00Z"
    verification["output_hashes"] = {"HTML/generated/index.html": digest}
    (evidence / "verification.json").write_text(json.dumps(verification))
    (evidence / "owner-approval.json").unlink()
    state_path = tmp_path / ".ai/state.json"
    state = json.loads(state_path.read_text())
    state["completed_phases"] = [
        phase for phase in state["completed_phases"] if phase != "design"
    ]
    state_path.write_text(json.dumps(state))
    if missing_verifier_checkpoint:
        node_path = tmp_path / ".ai/node-state.json"
        nodes = json.loads(node_path.read_text())
        nodes["nodes"].pop("design/verify-html-baseline/phase", None)
        node_path.write_text(json.dumps(nodes))

    def unexpected_agent(*args: object, **kwargs: object) -> dict[str, object]:
        raise AssertionError("verified HTML recovery must not launch an agent")

    monkeypatch.setattr("ai_workflow.execution._run_adapter", unexpected_agent)
    assert main(["start-generatehtml", "--project", str(tmp_path)]) == 0
    assert (tmp_path / "HTML/approved/index.html").read_text() == generated.read_text()
    assert progress_snapshot(tmp_path, "design")["percent"] == 100


def test_design_evidence_accepts_explicit_deferrals_without_relaxing_other_phases(
    tmp_path: Path,
) -> None:
    path = tmp_path / ".ai/evidence/design/verification.json"
    path.parent.mkdir(parents=True)
    payload = {
        "feature_id": "design", "requirement_ids": ["ACC-001"],
        "changed_files": [], "checks": [{"name": "browser", "status": "deferred"}],
        "reviews": [], "verified": True, "approved": True, "findings": [],
        "output_hashes": {},
        "recovery": {"classification": "browser_runtime_deferred_prd_only"},
    }
    path.write_text(json.dumps(payload))
    assert not _artifact_ok(path, "verified-true")
    generated = tmp_path / "HTML/generated"
    generated.mkdir(parents=True)
    draft = generated / "index.html"
    draft.write_text(_capture_html("Account"))
    digest = hashlib.sha256(draft.read_bytes()).hexdigest()
    payload["output_hashes"] = {"HTML/generated/index.html": digest}
    path.write_text(json.dumps(payload))
    (path.parent / "source-checks.json").write_text(
        json.dumps(
            {
                "approved": True,
                "exit_code": 0,
                "checks": [
                    {"name": "source", "status": "passed"},
                    {"name": "browser", "status": "deferred"},
                ],
                "output_hashes": payload["output_hashes"],
            }
        )
    )
    assert _artifact_ok(path, "verified-true")
    other = tmp_path / "backend.json"
    other.write_text(json.dumps(payload))
    assert not _artifact_ok(other, "verified-true")
    payload["verified"] = False
    path.write_text(json.dumps(payload))
    assert not _artifact_ok(path, "verified-true")


@pytest.mark.parametrize("phase", ["frontend", "mobile", "backend"])
def test_required_evidence_is_aligned_with_contract_and_lease(tmp_path: Path, phase: str) -> None:
    from ai_workflow.execution import _acquire_path_lease, _complete_task_contract

    output = f".ai/evidence/features/api-contracts/{phase}.json"
    seed = {
        "feature_id": "api-contracts", "requirement_ids": ["API-001"],
        "allowed_paths": [
            "packages/api-client/**", ".ai/evidence/features/api-contracts/implementation.json"
        ],
        "completion_evidence": [".ai/evidence/features/api-contracts/implementation.json"],
    }
    contract = _complete_task_contract(
        tmp_path, f"{phase}/implement/api-contracts", phase, [], {}, seed,
        required_output=output, verification="evidence-schema",
    )
    assert contract["expected_outputs"] == contract["completion_evidence"] == [output]
    assert output in contract["allowed_paths"]
    assert ".ai/**" not in contract["allowed_paths"]
    _acquire_path_lease(tmp_path, contract)
    leases = json.loads((tmp_path / ".ai/path-leases.json").read_text())["leases"]
    assert output in leases[0]["paths"]
    seed["forbidden_paths"] = [output]
    with pytest.raises(RuntimeError, match="conflicts with forbidden"):
        _complete_task_contract(
            tmp_path, f"{phase}/implement/api-contracts", phase, [], {}, seed,
            required_output=output,
        )


def _fake_agent_with_html_checks(
    project: Path, adapter: str, prompt: str,
) -> dict[str, object]:
    result = _fake_agent(project, adapter, prompt)
    if "Phase/node: design/establish-html-baseline" in prompt:
        draft = project / "HTML/generated/index.html"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(_capture_html("Account"))
        checks = project / ".ai/evidence/design/source-checks.json"
        checks.write_text(json.dumps({
            "status": "passed", "exit_code": 0,
            "output_hashes": {
                "HTML/generated/index.html": hashlib.sha256(draft.read_bytes()).hexdigest()
            },
        }))
    return result


@pytest.mark.parametrize("nested", [False, True])
def test_blocked_frontend_stops_before_next_feature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool,
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\nFrontend framework: React\nBackend framework: FastAPI\n"
        "- ACC-001 View account.\n- ACC-002 Update account.\n"
    )
    implementation_calls = []

    def blocked_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        if "Phase/node: frontend/implement-frontend-slices" not in prompt:
            return _fake_agent_with_html_checks(project, adapter, prompt)
        implementation_calls.append(prompt)
        path = project / re.search(r"Required output: (.+)", prompt).group(1)
        path = Path(str(path).replace("{feature_id}", "acc-001"))
        path.parent.mkdir(parents=True, exist_ok=True)
        blocker = {"status": "BLOCKED", "blockers": [{"code": "MISSING_CLIENT"}]}
        path.write_text(json.dumps({"reviews": [blocker]} if nested else blocker))
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.execution._run_adapter", blocked_agent)
    assert main([
        "start-generatehtml", "--project", str(tmp_path), "--github-user", "test-user"
    ]) == 0
    assert main([
        "start-frontend", "--project", str(tmp_path), "--github-user", "test-user"
    ]) == 1
    assert len(implementation_calls) == 1
    state = json.loads((tmp_path / ".ai/state.json").read_text())
    assert "frontend" not in state["completed_phases"]


def test_frontend_requires_separate_html_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\nFrontend framework: React\nBackend framework: FastAPI\n"
        "- ACC-001 View account.\n"
    )
    calls = []
    foundations = []

    def agent(
        project: Path, adapter: str, prompt: str, *, timeout_seconds: int | None = None,
    ) -> dict[str, object]:
        del timeout_seconds
        calls.append(re.search(r"Phase/node: ([a-z-]+)/", prompt).group(1))
        result = _fake_agent_with_html_checks(project, adapter, prompt)
        if "Phase/node: frontend/prepare-client-foundation" in prompt:
            foundations.append(prompt)
            if len(foundations) == 1:
                (project / "apps/frontend/playwright.config.ts").unlink()
        return result

    monkeypatch.setattr("ai_workflow.execution._run_adapter", agent)
    frontend = ["start-frontend", "--project", str(tmp_path), "--adapter", "codex-reviewed"]
    assert main(frontend) == 1
    assert "start-generatehtml --project . --adapter codex-reviewed" in capsys.readouterr().err
    assert not calls
    assert not (tmp_path / "HTML").exists()

    assert main([
        "start-generatehtml", "--project", str(tmp_path), "--github-user", "test-user"
    ]) == 0
    state_path = tmp_path / ".ai/state.json"
    state = json.loads(state_path.read_text())
    state["completed_phases"] = [
        phase for phase in state["completed_phases"] if phase != "design"
    ]
    state_path.write_text(json.dumps(state))
    _require_frontend_baseline(tmp_path, "codex-reviewed")
    state = json.loads(state_path.read_text())
    assert "design" in state["completed_phases"]
    state["completed_phases"] = [
        phase for phase in state["completed_phases"] if phase != "backend"
    ]
    state_path.write_text(json.dumps(state))
    calls.clear()
    assert main(frontend) == 0
    assert calls and set(calls) == {"frontend"}
    assert len(foundations) == 2
    assert "framework scaffold is incomplete" in foundations[1]
    assert (tmp_path / "apps/frontend/playwright.config.ts").is_file()

    calls.clear()
    state = json.loads(state_path.read_text())
    state["completed_phases"] = [
        phase for phase in state["completed_phases"] if phase != "frontend"
    ]
    state_path.write_text(json.dumps(state))
    nodes_path = tmp_path / ".ai/node-state.json"
    nodes = json.loads(nodes_path.read_text())
    nodes["nodes"]["frontend/implement-frontend-slices/acc-001"]["cache_key"] = "stale"
    nodes_path.write_text(json.dumps(nodes))
    missing_scaffold = [tmp_path / "tests/contract", tmp_path / "tests/e2e"]
    for directory in missing_scaffold:
        directory.rmdir()
    assert main(frontend) == 0
    assert not calls
    assert all(directory.is_dir() for directory in missing_scaffold)

    approved = next((tmp_path / "HTML" / "approved").rglob("*.html"))
    approved.write_text(approved.read_text() + "<!-- design changed -->")
    calls.clear()
    assert main(frontend) == 1
    assert "start-generatehtml" in capsys.readouterr().err
    assert not calls


def test_html_schema_error_retries_only_verifier_with_precise_feedback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nBackend framework: FastAPI\n\n- ACC-001 View account.\n"
    )
    calls = []

    def agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        node = re.search(r"Phase/node: [a-z-]+/([a-z-]+)", prompt).group(1)
        calls.append(node)
        result = _fake_agent(project, adapter, prompt)
        if node == "verify-html-baseline" and calls.count(node) == 1:
            path = project / ".ai/evidence/design/verification.json"
            path.write_text(json.dumps({
                "feature_id": "design", "requirement_ids": ["ACC-001"],
                "changed_files": [], "checks": [], "reviews": [], "verified": True,
                "unsupported_field": True,
            }))
        elif node == "verify-html-baseline":
            assert "unsupported_field" in prompt
            assert "Evidence format correction only" in prompt
        return result

    monkeypatch.setattr("ai_workflow.execution._run_adapter", agent)
    assert main([
        "start-generatehtml", "--project", str(tmp_path), "--github-user", "test-user"
    ]) == 0
    assert calls.count("verify-html-baseline") == 2
    assert "repair-html-baseline" not in calls


def test_html_approval_is_bound_to_passing_source_hashes(tmp_path: Path) -> None:
    generated = tmp_path / "HTML" / "generated"
    generated.mkdir(parents=True)
    index = generated / "index.html"
    index.write_text("<!doctype html><title>Reviewed draft</title>")
    digest = hashlib.sha256(index.read_bytes()).hexdigest()
    evidence = tmp_path / ".ai" / "evidence" / "design"
    evidence.mkdir(parents=True)
    (tmp_path / ".ai" / "design-inputs.json").write_text(json.dumps({"mode": "prd_only"}))
    (evidence / "source-checks.json").write_text(
        json.dumps(
            {
                "status": "passed",
                "exit_code": 0,
                "output_hashes": {"HTML/generated/index.html": digest},
            }
        )
    )

    with pytest.raises(RuntimeError, match="passing independent verification"):
        approve_generated_html(tmp_path)
    (evidence / "verification.json").write_text(json.dumps({"verified": True}))
    result = approve_generated_html(tmp_path)
    assert result["approved"] is True
    assert result["browser_evidence_claimed"] is False
    assert (tmp_path / "HTML" / "approved" / "index.html").read_text() == index.read_text()

    index.write_text("<!doctype html><title>Changed after checks</title>")
    with pytest.raises(RuntimeError, match="changed after source checks"):
        approve_generated_html(tmp_path)

    index.write_text("<!doctype html><title>Reviewed draft</title>")
    approved = tmp_path / "HTML" / "approved" / "index.html"
    approved.write_text("<!doctype html><title>Tampered approval</title>")
    with pytest.raises(RuntimeError, match="approved baseline changed"):
        validate_html_approval(tmp_path)


def test_html_approval_accepts_semantic_source_check_evidence(tmp_path: Path) -> None:
    generated = tmp_path / "HTML" / "generated"
    generated.mkdir(parents=True)
    index = generated / "index.html"
    index.write_text("<!doctype html><title>Reviewed draft</title>")
    digest = hashlib.sha256(index.read_bytes()).hexdigest()
    evidence = tmp_path / ".ai" / "evidence" / "design"
    evidence.mkdir(parents=True)
    (tmp_path / ".ai" / "design-inputs.json").write_text(
        json.dumps({"mode": "prd_only"})
    )
    (evidence / "verification.json").write_text(json.dumps({"verified": True}))
    (evidence / "source-checks.json").write_text(json.dumps({
        "verified": True,
        "approved": True,
        "checks": [
            {"name": "source", "status": "passed"},
            {"name": "browser", "status": "deferred"},
        ],
        "output_hashes": {"HTML/generated/index.html": digest},
    }))

    assert approve_generated_html(tmp_path)["approved"] is True
    assert validate_html_approval(tmp_path)["approved"] is True


def test_prd_only_html_rejects_nonfunctional_account_baseline(tmp_path: Path) -> None:
    generated = tmp_path / "HTML" / "generated"
    generated.mkdir(parents=True)
    login = generated / "web--login.html"
    login.write_text(
        '<!doctype html><body data-route="/login"><label>Email<input type="email"></label>'
        '<p>This static control does not submit.</p><button type="button">Continue</button></body>'
    )
    digest = hashlib.sha256(login.read_bytes()).hexdigest()
    evidence = tmp_path / ".ai" / "evidence" / "design"
    evidence.mkdir(parents=True)
    (tmp_path / ".ai" / "design-inputs.json").write_text(
        json.dumps({"mode": "prd_only"})
    )
    (evidence / "verification.json").write_text(json.dumps({"verified": True}))
    (evidence / "source-checks.json").write_text(
        json.dumps(
            {
                "status": "passed",
                "exit_code": 0,
                "output_hashes": {"HTML/generated/web--login.html": digest},
            }
        )
    )

    with pytest.raises(RuntimeError, match="PRD-only HTML semantic checks failed"):
        approve_generated_html(tmp_path)


def test_nonretryable_verifier_evidence_stops_without_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nBackend framework: FastAPI\n\n- ACC-001 User can view an account.\n"
    )
    calls: list[str] = []

    def blocked_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        node = re.search(r"Phase/node: [a-z-]+/([a-z-]+)", prompt).group(1)  # type: ignore[union-attr]
        calls.append(node)
        if node != "verify-html-baseline":
            return _fake_agent(project, adapter, prompt)
        output = re.search(r"Required output: (.+)", prompt).group(1)  # type: ignore[union-attr]
        path = project / output
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "verified": False,
                    "status": "blocked",
                    "recovery": {
                        "classification": "approval/dependency",
                        "retryable_without_new_evidence": False,
                        "next_action": "$start-generatehtml --approve-html",
                    },
                }
            )
        )
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.execution._run_adapter", blocked_agent)
    assert (
        main(
            [
                "start-generatehtml",
                "--project",
                str(tmp_path),
                "--github-user",
                "test-user",
                "--adapter",
                "codex",
            ]
        )
        == 1
    )
    relevant = [node for node in calls if node in {"verify-html-baseline", "repair-html-baseline"}]
    assert relevant == ["verify-html-baseline"]
    assert "$start-generatehtml --approve-html" in capsys.readouterr().err


def test_codex_skills_are_directly_discoverable_from_agents_submodule() -> None:
    root = Path(__file__).resolve().parents[1]
    catalog = json.loads((root / "skills" / "catalog.json").read_text())
    for item in catalog["skills"]:
        skill = root / item["path"]
        content = skill.read_text()
        assert "{{WORKFLOW_PATH}}" not in content
        assert ".agents" in content


def test_agent_node_retries_with_failure_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nBackend framework: FastAPI\n\n- ACC-001 User can view an account.\n"
    )
    attempts = 0

    def flaky_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        nonlocal attempts
        attempts += 1
        assert "build-context-bundle/SKILL.md" in prompt
        bundle_match = re.search(r"Bounded context bundle: (.+)", prompt)
        assert bundle_match
        bundle = json.loads(Path(bundle_match.group(1)).read_text())
        assert bundle["version"] == 2
        assert len(bundle["selected_files"]) <= 12
        assert bundle["selected_characters"] <= 60000
        contract = bundle["task_contract"]
        assert contract["status"] == "READY"
        schema = json.loads(
            (
                Path(__file__).resolve().parents[1] / "base/schemas/task-contract.schema.json"
            ).read_text()
        )
        Draft202012Validator(schema).validate(contract)
        leases = json.loads((project / ".ai/path-leases.json").read_text())["leases"]
        assert len(leases) == 1
        assert leases[0]["task_id"] == contract["task_id"]
        assert leases[0]["paths"] == contract["allowed_paths"]
        assert "`jsonschema`" in prompt
        assert "orchestrator" in prompt
        if attempts == 1:
            assert "recover-failure/SKILL.md" not in prompt
            assert bundle["prior_failure"] is None
            return {"returncode": 1, "stdout_tail": "", "stderr_tail": "temporary failure"}
        if attempts == 2:
            assert "Retry context from the prior failed attempt" in prompt
            assert "recover-failure/SKILL.md" in prompt
            assert "temporary failure" in bundle["prior_failure"]
        return _fake_agent(project, adapter, prompt)

    monkeypatch.setattr("ai_workflow.execution._run_adapter", flaky_agent)
    arguments = [
        "start-design",
        "--project",
        str(tmp_path),
        "--github-user",
        "test-user",
        "--adapter",
        "codex",
    ]
    assert main(arguments) == 0
    failures = (tmp_path / ".ai" / "failures.jsonl").read_text().splitlines()
    record = json.loads(failures[0])
    assert record["status"] == "resolved"
    assert record["attempts"] == 1
    tracked = issue_summary(tmp_path)
    assert tracked["total_occurrences"] == 1
    assert tracked["unresolved"] == 0
    assert tracked["resolved"] == 1
    assert json.loads((tmp_path / ".ai/path-leases.json").read_text())["leases"] == []


def test_agent_node_does_not_retry_quota_or_environment_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nBackend framework: FastAPI\n\n- ACC-001 User can view an account.\n"
    )
    attempts = 0

    def unavailable_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        nonlocal attempts
        del project, adapter, prompt
        attempts += 1
        return {
            "returncode": 1,
            "stdout_tail": "",
            "stderr_tail": "Usage limit reached. Purchase more credits.",
        }

    monkeypatch.setattr("ai_workflow.execution._run_adapter", unavailable_agent)
    arguments = [
        "start-design",
        "--project",
        str(tmp_path),
        "--github-user",
        "test-user",
        "--adapter",
        "codex",
    ]
    assert main(arguments) == 1
    assert attempts == 1
    failure = json.loads((tmp_path / ".ai" / "failures.jsonl").read_text().splitlines()[0])
    assert failure["status"] == "blocked"
    assert failure["attempts"] == 0
    assert failure["failure_class"] == "adapter quota is unavailable"


@pytest.mark.parametrize("second_distinct", [True, False])
def test_backend_scoped_dependency_repair_requires_new_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_distinct: bool
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nBackend framework: FastAPI\n\n- ACC-001 User can view an account.\n"
    )
    target_feature: str | None = None
    attempts = 0
    repairs: list[int] = []

    def agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        nonlocal target_feature, attempts
        if "Phase/node: backend/implement-backend-slices" not in prompt:
            return _fake_agent(project, adapter, prompt)
        bundle = re.search(r"Bounded context bundle: (.+)", prompt)
        assert bundle
        feature = json.loads(Path(bundle.group(1)).read_text())["task_contract"]["feature_id"]
        if target_feature is None:
            target_feature = feature
        if feature != target_feature or attempts >= 2:
            return _fake_agent(project, adapter, prompt)
        attempts += 1
        output = project / f".ai/evidence/features/{feature}/backend.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps({
            "feature_id": feature,
            "requirement_ids": ["ACC-001"],
            "changed_files": [],
            "checks": [{"name": "migration", "status": "failed"}],
            "reviews": [{
                "type": "scope_repair_request",
                "status": "blocked",
                "paths": ["apps/backend/shared_migration.py"],
                "details": f"migration defect {attempts if second_distinct else 1}",
            }],
            "verified": False,
        }))
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    def scoped_requests(
        project: Path, phase: str, evidence_path: Path, contract: dict[str, object]
    ) -> list[tuple[list[str], str]]:
        del project, phase, contract
        finding = json.loads(evidence_path.read_text())["reviews"][0]["details"]
        return [(["apps/backend/shared_migration.py"], finding)]

    def repair(*args: object) -> tuple[bool, str]:
        repairs.append(int(args[-1]))
        return True, "repaired"

    monkeypatch.setattr("ai_workflow.execution._run_adapter", agent)
    monkeypatch.setattr("ai_workflow.execution._scope_repair_requests", scoped_requests)
    monkeypatch.setattr("ai_workflow.execution._run_scoped_dependency_repair", repair)
    result = main([
        "start-backend", "--project", str(tmp_path), "--github-user", "test-user",
        "--backend", "fastapi",
    ])
    assert result == (0 if second_distinct else 1)
    assert attempts == 2
    assert repairs == ([1, 2] if second_distinct else [1])
    assert json.loads((tmp_path / ".ai/path-leases.json").read_text())["leases"] == []


def test_scoped_repair_requires_actual_source_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "apps/backend/shared_migration.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n")
    paths = [source.relative_to(tmp_path).as_posix()]
    feature = {"feature_id": "sample", "task_id": "TASK-SAMPLE", "allowed_paths": paths}
    monkeypatch.setattr(
        "ai_workflow.execution._prompt",
        lambda project, phase, node, state, repair_feature, inputs, instruction: (
            node["required_output"],
            {
                "task_id": repair_feature["task_id"],
                "agent": node["agent"],
                "allowed_paths": repair_feature["allowed_paths"],
            },
        ),
    )
    monkeypatch.setattr("ai_workflow.execution.record_attempt", lambda *args, **kwargs: None)

    def repair_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        del adapter
        output = project / prompt
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps({
            "feature_id": "sample",
            "requirement_ids": ["FR-001"],
            "changed_files": paths,
            "checks": [{"name": "migration", "status": "passed"}],
            "reviews": [],
            "verified": True,
        }))
        return {"returncode": 0, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr("ai_workflow.execution._run_adapter", repair_agent)
    arguments = (tmp_path, "codex", "backend", {"agent": "test"}, {}, feature, "failed.json", paths)
    repaired, reason = _run_scoped_dependency_repair(*arguments, 1)
    assert not repaired and "actual in-scope change" in reason

    source.write_text("before\n")

    def changing_agent(project: Path, adapter: str, prompt: str) -> dict[str, object]:
        source.write_text("after\n")
        return repair_agent(project, adapter, prompt)

    monkeypatch.setattr("ai_workflow.execution._run_adapter", changing_agent)
    repaired, reason = _run_scoped_dependency_repair(*arguments, 2)
    assert repaired and "separate exact-file lease" in reason
    assert json.loads((tmp_path / ".ai/path-leases.json").read_text())["leases"] == []


def test_scope_repair_request_fingerprints_distinct_findings(tmp_path: Path) -> None:
    source = tmp_path / "apps/backend/shared_migration.py"
    source.parent.mkdir(parents=True)
    source.write_text("migration\n")
    evidence = tmp_path / "backend.json"
    payload = {
        "reviews": [{
            "type": "scope_repair_request",
            "status": "blocked",
            "paths": ["apps/backend/shared_migration.py"],
            "details": "first migration defect",
        }]
    }
    evidence.write_text(json.dumps(payload))
    contract = {"allowed_paths": [], "forbidden_paths": []}
    first = _scope_repair_request(tmp_path, "backend", evidence, contract)
    assert first is not None and first[0] == ["apps/backend/shared_migration.py"]
    payload["reviews"][0]["details"] = "second migration defect"
    evidence.write_text(json.dumps(payload))
    second = _scope_repair_request(tmp_path, "backend", evidence, contract)
    assert second is not None and second[1] != first[1]


def test_resume_build_rejects_a_different_git_branch(tmp_path: Path) -> None:
    (tmp_path / "PRD.md").write_text("# Account\n\n- ACC-001 User can view an account.\n")
    arguments = [
        "init",
        "--project",
        str(tmp_path),
        "--prd",
        "PRD.md",
        "--github-user",
        "test-user",
    ]
    assert main(arguments) == 0
    assert run_git(tmp_path, "switch", "-c", "ai/test-user/other-feature")[0] == 0
    assert main(["resume-build", "--project", str(tmp_path)]) == 1


def test_start_build_runs_every_phase_from_auto_discovered_prd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text("# Account\n\n- ACC-001 User can view an account.\n")
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    arguments = [
        "start-build",
        "--project",
        str(tmp_path),
        "--frontend",
        "react",
        "--backend",
        "fastapi",
        "--github-user",
        "test-user",
        "--adapter",
        "codex",
    ]
    assert main(arguments) == 0
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["status"] == "complete"
    assert state["completed_phases"] == list(PHASES)
    assert (tmp_path / "HTML" / "approved" / "index.html").is_file()
    assert (tmp_path / "apps" / "frontend" / "src" / "main.tsx").is_file()
    assert (tmp_path / "apps" / "backend" / "app" / "main.py").is_file()


def test_start_build_uses_frameworks_declared_in_prd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\n"
        "Frontend framework: Next.js\n"
        "Backend framework: Django REST Framework\n\n"
        "- ACC-001 User can view an account.\n"
    )
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    arguments = [
        "start-build",
        "--project",
        str(tmp_path),
        "--github-user",
        "test-user",
        "--adapter",
        "codex",
    ]
    assert main(arguments) == 0
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["frameworks"] == {
        "frontend": "nextjs",
        "mobile": "unknown",
        "desktop": "unknown",
        "python_package": "unknown",
        "backend": "django-drf",
        "deployment": "unknown",
    }
    assert (tmp_path / "apps" / "frontend" / "app" / "page.tsx").is_file()
    assert (tmp_path / "apps" / "backend" / "manage.py").is_file()


def test_start_build_defers_aws_even_when_explicitly_declared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\n"
        "Frontend framework: React\n"
        "Backend framework: FastAPI\n"
        "Deployment provider: AWS\n\n"
        "- ACC-001 User can view an account.\n"
    )
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    assert (
        main(
            [
                "start-build",
                "--project",
                str(tmp_path),
                "--github-user",
                "test-user",
                "--adapter",
                "codex",
            ]
        )
        == 0
    )
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["frameworks"]["deployment"] == "unknown"
    assert "deployment" in state["completed_phases"]
    assert not (tmp_path / "infra" / "environments" / "production").exists()
    assert not (tmp_path / ".github" / "workflows" / "deploy-production.yml").exists()
    decisions = [
        json.loads(line) for line in (tmp_path / ".ai" / "decisions.jsonl").read_text().splitlines()
    ]
    assert any(
        item.get("decision") == "optional_phase_skipped" and item.get("phase") == "deployment"
        for item in decisions
    )


@pytest.mark.parametrize("ci_provider", ["GitHub Actions", "GitLab CI"])
def test_start_deployment_resumes_after_one_shot_build_with_cicd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ci_provider: str
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nFrontend framework: React\nBackend framework: FastAPI\n"
        f"Deployment provider: AWS\nCI/CD provider: {ci_provider}\n\n"
        "- ACC-001 User can view an account.\n"
    )
    calls: list[str] = []

    def recording_agent(
        project: Path, adapter: str, prompt: str, *, timeout_seconds: int | None = None,
    ) -> dict[str, object]:
        calls.append(re.search(r"Phase/node: ([a-z-]+)/([a-z-]+)", prompt).group(0))  # type: ignore[union-attr]
        return _fake_agent(project, adapter, prompt, timeout_seconds=timeout_seconds)

    monkeypatch.setattr("ai_workflow.execution._run_adapter", recording_agent)
    assert main([
        "start-build", "--project", str(tmp_path), "--github-user", "test-user",
        "--adapter", "codex",
    ]) == 0

    assert main([
        "start-deployment", "--project", str(tmp_path), "--deployment", "aws",
        "--adapter", "codex",
    ]) == 0
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["frameworks"]["deployment"] == "aws"
    assert "deployment" in state["completed_phases"]
    assert (tmp_path / ".ai/evidence/deployment/ci-verification.json").is_file()
    assert (tmp_path / ".ai/evidence/gates/deployment.json").is_file()
    selection = json.loads((tmp_path / ".ai/selected-packs.json").read_text())
    assert {item["name"] for item in selection["selected_packs"]} >= {"aws", "cicd"}
    calls.clear()
    assert main([
        "start-deployment", "--project", str(tmp_path), "--deployment", "aws",
        "--adapter", "codex",
    ]) == 0
    assert calls == []
    pipeline = (
        tmp_path / ".gitlab-ci.yml" if ci_provider == "GitLab CI"
        else tmp_path / ".github/workflows/ci.yml"
    )
    pipeline.write_text(pipeline.read_text() + "# changed pipeline\n")
    assert main([
        "start-deployment", "--project", str(tmp_path), "--deployment", "aws",
        "--adapter", "codex",
    ]) == 0
    assert "Phase/node: deployment/verify-cicd-pipeline" in calls
    assert "Phase/node: deployment/verify-deployment-assets" in calls
    assert "Phase/node: backend/verify-backend" not in calls


def test_start_build_rejects_explicit_deployment_flag(tmp_path: Path) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nFrontend framework: React\nBackend framework: FastAPI\n"
    )
    assert (
        main(
            [
                "start-build",
                "--project",
                str(tmp_path),
                "--github-user",
                "test-user",
                "--deployment",
                "aws",
            ]
        )
        == 1
    )
    assert not (tmp_path / ".ai" / "state.json").exists()


def test_one_shot_defers_deployment_saved_by_an_older_build(tmp_path: Path) -> None:
    (tmp_path / "PRD.md").write_text(_valid_generated_prd(aws=True))
    StateStore(tmp_path).create(
        project_id="legacy-build",
        mode="new",
        frontend="react",
        backend="fastapi",
        baseline=None,
        branch=None,
        assumptions=["PRD source: PRD.md"],
        deployment="aws",
    )

    assert (
        main(
            [
                "one-shot",
                "--project",
                str(tmp_path),
                "--prd",
                "PRD.md",
                "--backend",
                "fastapi",
            ]
        )
        == 0
    )

    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["frameworks"]["deployment"] == "unknown"
    decisions = [
        json.loads(line) for line in (tmp_path / ".ai" / "decisions.jsonl").read_text().splitlines()
    ]
    assert any(item.get("decision") == "deployment_deferred" for item in decisions)


def test_live_deployment_commands_are_explicit_and_promote_the_staging_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "ai/test-user/aws-release"
    _initialize_token_repository(tmp_path, "frontend", branch)
    store = StateStore(tmp_path)
    state = store.create(
        project_id="aws-release",
        mode="new",
        frontend="react",
        backend="fastapi",
        baseline=None,
        branch=branch,
        assumptions=[],
        deployment="aws",
    )
    state["completed_phases"] = list(PHASES[: PHASES.index("deployment") + 1])
    store.save(state)
    evidence_root = tmp_path / ".ai" / "evidence" / "deployment"
    evidence_root.mkdir(parents=True, exist_ok=True)
    readiness_checks = [
        {"name": f"check-{index}", "passed": True, "evidence": "verified"} for index in range(8)
    ]
    (evidence_root / "readiness.json").write_text(
        json.dumps(
            {
                "provider": "aws",
                "verified": True,
                "generation_cloud_mutation": False,
                "checks": readiness_checks,
                "unresolved_critical": [],
                "artifact_policy": "build-once-promote-digest",
                "production_approval": "protected-environment-required",
                "checked_at": "2026-08-16T00:00:00Z",
            }
        )
    )
    digest = f"sha256:{'a' * 64}"
    source_commit = run_git(tmp_path, "rev-parse", "HEAD")[1]
    (evidence_root / "release.json").write_text(
        json.dumps(
            {
                "provider": "aws",
                "verified": True,
                "source_commit": source_commit,
                "artifact_digest": digest,
                "sbom": True,
                "provenance": True,
                "scan_passed": True,
                "checked_at": "2026-08-16T00:00:00Z",
            }
        )
    )

    def fake_deploy(project: Path, groups: list[str]) -> dict[str, object]:
        group = groups[0]
        environment = group.removeprefix("deploy-")
        (project / ".ai" / "evidence" / "deployment" / f"{environment}.json").write_text(
            json.dumps(
                {
                    "provider": "aws",
                    "environment": environment,
                    "operation": "deploy",
                    "verified": True,
                    "source_commit": source_commit,
                    "artifact_digest": digest,
                    "deployment_id": f"deployment-{environment}",
                    "account_id": "123456789012",
                    "region": "us-east-1",
                    "checks": [{"name": "smoke", "passed": True}],
                    "checked_at": "2026-08-16T00:00:00Z",
                }
            )
        )
        return {"passed": True}

    monkeypatch.setattr("ai_workflow.deployment.run_command_groups", fake_deploy)
    assert main(["deployment-status", "--project", str(tmp_path)]) == 0
    assert main(["deploy-staging", "--project", str(tmp_path)]) == 0
    assert main(["deploy-staging", "--project", str(tmp_path), "--execute"]) == 0
    assert main(["deploy-production", "--project", str(tmp_path), "--execute"]) == 1
    staging_path = evidence_root / "staging.json"
    staging_evidence = json.loads(staging_path.read_text())
    staging_evidence["source_commit"] = "0" * 40
    staging_path.write_text(json.dumps(staging_evidence))
    assert (
        main(
            [
                "deploy-production",
                "--project",
                str(tmp_path),
                "--execute",
                "--approve-production",
            ]
        )
        == 1
    )
    staging_evidence["source_commit"] = source_commit
    staging_path.write_text(json.dumps(staging_evidence))
    assert (
        main(
            [
                "deploy-production",
                "--project",
                str(tmp_path),
                "--execute",
                "--approve-production",
            ]
        )
        == 0
    )
    production = json.loads((evidence_root / "production.json").read_text())
    assert (
        production["artifact_digest"]
        == json.loads((evidence_root / "staging.json").read_text())["artifact_digest"]
    )
    monkeypatch.setattr(
        "ai_workflow.deployment.run_command_groups", lambda *_args: {"passed": True}
    )
    assert main(["deploy-staging", "--project", str(tmp_path), "--execute"]) == 1


def test_deployment_structure_uses_the_prd_selected_ci_provider(tmp_path: Path) -> None:
    pack = tmp_path / "pack"
    rules = pack / "rules"
    rules.mkdir(parents=True)
    (rules / "project-structure.json").write_text(
        json.dumps(
            {
                "framework": "aws",
                "target_root": ".",
                "required_paths": [],
                "required_directories": [],
                "ci_provider_paths": {
                    "github-actions": [".github/workflows/deploy-production.yml"],
                    "gitlab-ci": [".gitlab-ci.yml"],
                },
                "ci_provider_required_text": {
                    "gitlab-ci": {".gitlab-ci.yml": ["stages:", "production"]}
                },
            }
        )
    )
    (tmp_path / "PRD.md").write_text("CI/CD provider: GitLab CI\n")
    with pytest.raises(RuntimeError, match="missing=.*gitlab-ci"):
        validate_structure(tmp_path, pack, "deployment")
    (tmp_path / ".gitlab-ci.yml").write_text("stages: [test, production]\n")
    report = validate_structure(tmp_path, pack, "deployment")
    assert report["valid"] is True
    assert report["ci_provider"] == "gitlab-ci"
    (tmp_path / "PRD.md").write_text("CI/CD provider: Jenkins\n")
    with pytest.raises(RuntimeError, match="unsupported CI/CD provider"):
        validate_structure(tmp_path, pack, "deployment")
    (tmp_path / "PRD.md").write_text("CI/CD provider: GitHub Actions\n")
    github_workflow = tmp_path / ".github" / "workflows" / "deploy-production.yml"
    github_workflow.parent.mkdir(parents=True)
    github_workflow.write_text("name: deploy production\n")
    report = validate_structure(tmp_path, pack, "deployment")
    assert report["valid"] is True
    assert report["ci_provider"] == "github-actions"
    docs_prd = tmp_path / "docs" / "PRD.md"
    docs_prd.parent.mkdir()
    docs_prd.write_text("CI/CD provider: GitLab CI\n")
    with pytest.raises(RuntimeError, match="conflicting CI/CD providers"):
        validate_structure(tmp_path, pack, "deployment")


def test_start_build_supports_flutter_only_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Mobile account\n\n"
        "Mobile framework: Flutter\n"
        "Backend framework: FastAPI\n\n"
        "- ACC-001 User can view an account on Android and iOS.\n"
    )
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    assert (
        main(
            [
                "start-build",
                "--project",
                str(tmp_path),
                "--github-user",
                "test-user",
                "--adapter",
                "codex",
            ]
        )
        == 0
    )
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["frameworks"] == {
        "frontend": "unknown",
        "mobile": "flutter",
        "desktop": "unknown",
        "python_package": "unknown",
        "backend": "fastapi",
        "deployment": "unknown",
    }
    assert state["completed_phases"] == list(PHASES)
    assert not (tmp_path / "apps" / "frontend").exists()
    assert (tmp_path / "apps" / "mobile" / "lib" / "main.dart").is_file()
    assert (tmp_path / "apps" / "mobile" / "android").is_dir()
    assert (tmp_path / "apps" / "mobile" / "ios").is_dir()
    assert (tmp_path / "apps" / "backend" / "app" / "main.py").is_file()


def test_start_build_supports_local_pyside6_desktop_without_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Floating desktop cat\n\n"
        "Desktop framework: Python Desktop\n\n"
        "- PET-001 A transparent animated cat floats above desktop windows and can be dragged.\n"
        "- PET-002 A context menu lets the user pause movement and exit safely.\n"
    )
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    assert (
        main(
            [
                "start-build",
                "--project",
                str(tmp_path),
                "--github-user",
                "test-user",
                "--adapter",
                "codex",
                "--desktop",
                "python",
            ]
        )
        == 0
    )
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["frameworks"] == {
        "frontend": "unknown",
        "mobile": "unknown",
        "desktop": "pyside6",
        "python_package": "unknown",
        "backend": "unknown",
        "deployment": "unknown",
    }
    assert state["completed_phases"] == list(PHASES)
    assert (tmp_path / "apps" / "desktop" / "pyproject.toml").is_file()
    assert (tmp_path / "apps" / "desktop" / "src" / "animations" / "__main__.py").is_file()
    assert not (tmp_path / "apps" / "backend").exists()


@pytest.mark.parametrize("mode", ["library", "CLI", "both"])
def test_start_build_supports_headless_python_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    (tmp_path / "PRD.md").write_text(
        f"# Command tools\n\nPython package: {mode}\n\n"
        "- TOOL-001 User can run a reusable conversion operation.\n"
    )
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    assert main([
        "start-build", "--project", str(tmp_path), "--github-user", "test-user",
        "--adapter", "codex",
    ]) == 0
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["frameworks"]["python_package"] == mode.lower()
    assert state["completed_phases"] == list(PHASES)
    assert (tmp_path / "packages" / "python" / "pyproject.toml").is_file()
    assert not (tmp_path / "apps" / "desktop").exists()
    assert not (tmp_path / "apps" / "backend").exists()
    assert not list((tmp_path / "HTML" / "approved").glob("*.html"))


def test_start_build_supports_gui_and_python_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Companion with tools\n\nDesktop framework: Python Desktop\n"
        "Python package: CLI\n\n"
        "- PET-001 User can run a desktop pet and a command-line tool.\n"
    )
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    assert main([
        "start-build", "--project", str(tmp_path), "--github-user", "test-user",
        "--adapter", "codex",
    ]) == 0
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["frameworks"]["desktop"] == "pyside6"
    assert state["frameworks"]["python_package"] == "cli"
    assert (tmp_path / "apps" / "desktop" / "pyproject.toml").is_file()
    assert (tmp_path / "packages" / "python" / "pyproject.toml").is_file()


def test_start_build_supports_web_and_flutter_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Everywhere account\n\n"
        "Frontend framework: React\n"
        "Mobile framework: Flutter\n"
        "Backend framework: Django REST Framework\n\n"
        "- ACC-001 User can view an account on web, Android, and iOS.\n"
    )
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    assert (
        main(
            [
                "start-build",
                "--project",
                str(tmp_path),
                "--github-user",
                "test-user",
                "--adapter",
                "codex",
            ]
        )
        == 0
    )
    assert (tmp_path / "apps" / "frontend" / "src" / "main.tsx").is_file()
    assert (tmp_path / "apps" / "mobile" / "lib" / "main.dart").is_file()
    assert (tmp_path / "apps" / "backend" / "manage.py").is_file()


def test_start_mobile_stops_without_building_declared_web(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Everywhere account\n\n"
        "Frontend framework: React\n"
        "Mobile framework: Flutter\n"
        "Backend framework: FastAPI\n\n"
        "- ACC-001 User can view an account.\n"
    )
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    assert (
        main(
            [
                "start-mobile",
                "--project",
                str(tmp_path),
                "--github-user",
                "test-user",
                "--adapter",
                "codex",
            ]
        )
        == 0
    )
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["completed_phases"] == [
        "bootstrap",
        "requirements",
        "backend",
        "design",
        "mobile",
    ]
    assert not (tmp_path / "apps" / "frontend").exists()
    assert (tmp_path / "apps" / "mobile" / "lib" / "main.dart").is_file()
    assert (tmp_path / "apps" / "backend" / "app" / "main.py").is_file()


def test_mobile_prompts_reject_shared_placeholders_and_preflight_native_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Mobile account\n\n"
        "Mobile framework: Flutter\n"
        "Backend framework: FastAPI\n\n"
        "- ACC-001 User can manage an account on Android and iOS.\n"
    )
    prompts: list[str] = []

    def recording_agent(*args: object, **kwargs: object) -> dict[str, object]:
        prompts.append(str(args[2]))
        return _fake_agent(*args, **kwargs)

    monkeypatch.setattr("ai_workflow.execution._run_adapter", recording_agent)
    assert (
        main(
            [
                "start-mobile",
                "--project",
                str(tmp_path),
                "--github-user",
                "test-user",
                "--adapter",
                "codex",
            ]
        )
        == 0
    )
    implementation = next(
        prompt for prompt in prompts if "mobile/implement-mobile-slices" in prompt
    )
    design = next(prompt for prompt in prompts if "mobile/sync-mobile-design" in prompt)
    assert "shared generic screen" in implementation
    assert "button with an empty callback" in implementation
    assert "native capture-environment preflight" in design
    assert "stop this node immediately without repair retries" in design


def test_start_build_requires_only_missing_framework_before_initialization(
    tmp_path: Path, capsys: object
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nFrontend framework: React\n\n- ACC-001 User can view an account.\n"
    )
    assert main(["start-build", "--project", str(tmp_path), "--github-user", "test-user"]) == 1
    assert "backend: django-drf or fastapi" in capsys.readouterr().err
    assert not (tmp_path / ".ai" / "state.json").exists()
    assert issue_summary(tmp_path)["unresolved"] == 1


def test_backend_run_does_not_require_a_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text("# Account\n\n- ACC-001 User can view an account.\n")
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    assert (
        main(
            [
                "start-backend",
                "--project",
                str(tmp_path),
                "--github-user",
                "test-user",
                "--backend",
                "fastapi",
            ]
        )
        == 0
    )
    state = json.loads((tmp_path / ".ai" / "state.json").read_text())
    assert state["completed_phases"] == ["bootstrap", "requirements", "backend"]
    assert (tmp_path / "apps" / "backend" / "app" / "main.py").is_file()


def test_completed_backend_uses_fast_verification_when_source_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nBackend framework: FastAPI\n\n- ACC-001 View account.\n"
    )
    calls: list[str] = []

    def recording_agent(*args: object, **kwargs: object) -> dict[str, object]:
        prompt = str(args[2])
        calls.append(prompt)
        return _fake_agent(*args, **kwargs)

    monkeypatch.setattr("ai_workflow.execution._run_adapter", recording_agent)
    assert main(
        [
            "start-backend",
            "--project",
            str(tmp_path),
            "--github-user",
            "test-user",
            "--backend",
            "fastapi",
        ]
    ) == 0

    calls.clear()
    frontend_test = tmp_path / "tests" / "frontend" / "account.test.tsx"
    frontend_test.parent.mkdir(parents=True)
    frontend_test.write_text("// client-only test\n")
    assert main(["start-generatehtml", "--project", str(tmp_path)]) == 0
    assert not [prompt for prompt in calls if "Phase/node: backend/" in prompt]

    calls.clear()
    backend_source = tmp_path / "apps" / "backend" / "app" / "main.py"
    backend_source.write_text(backend_source.read_text() + "\n# changed\n")
    assert main(["start-backend", "--project", str(tmp_path)]) == 0

    assert len(calls) == 1
    assert "verify-backend" in calls[0]
    assert "implement-backend-slices" not in calls[0]


def test_generatehtml_uses_backend_fast_verification_for_stale_prerequisite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nBackend framework: FastAPI\n\n- ACC-001 View account.\n"
    )
    calls: list[str] = []

    def recording_agent(*args: object, **kwargs: object) -> dict[str, object]:
        prompt = str(args[2])
        calls.append(prompt)
        return _fake_agent(*args, **kwargs)

    monkeypatch.setattr("ai_workflow.execution._run_adapter", recording_agent)
    assert main(
        [
            "start-generatehtml",
            "--project",
            str(tmp_path),
            "--github-user",
            "test-user",
            "--backend",
            "fastapi",
        ]
    ) == 0

    calls.clear()
    state_path = tmp_path / ".ai" / "state.json"
    state = json.loads(state_path.read_text())
    state["completed_phases"] = ["bootstrap", "requirements"]
    state_path.write_text(json.dumps(state))
    assert main(["start-generatehtml", "--project", str(tmp_path)]) == 0
    assert not [prompt for prompt in calls if "Phase/node: backend/" in prompt]

    calls.clear()
    backend_source = tmp_path / "apps" / "backend" / "app" / "main.py"
    backend_source.write_text(backend_source.read_text() + "\n# changed\n")
    assert main(["start-generatehtml", "--project", str(tmp_path)]) == 0

    backend_calls = [prompt for prompt in calls if "Phase/node: backend/" in prompt]
    assert len(backend_calls) == 1
    assert "verify-backend" in backend_calls[0]
    assert all("implement-backend-slices" not in prompt for prompt in backend_calls)


def test_backend_first_migration_invalidates_completed_downstream_phases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "PRD.md").write_text(
        "# Account\n\nBackend framework: FastAPI\n\n- ACC-001 View account.\n"
    )
    monkeypatch.setattr("ai_workflow.execution._run_adapter", _fake_agent)
    assert main(
        [
            "start-generatehtml",
            "--project",
            str(tmp_path),
            "--github-user",
            "test-user",
        ]
    ) == 0
    state_path = tmp_path / ".ai" / "state.json"
    state = json.loads(state_path.read_text())
    state["completed_phases"] = ["bootstrap", "requirements", "design"]
    state_path.write_text(json.dumps(state))

    assert main(["start-backend", "--project", str(tmp_path)]) == 0
    state = json.loads(state_path.read_text())
    assert state["completed_phases"] == ["bootstrap", "requirements", "backend"]


def test_structure_contract_fails_closed_for_missing_paths(tmp_path: Path) -> None:
    pack = Path(__file__).resolve().parents[1] / "reactjs"
    with pytest.raises(RuntimeError, match="structure is invalid"):
        validate_structure(tmp_path, pack, "frontend")
    report = json.loads((tmp_path / ".ai" / "evidence" / "structure" / "frontend.json").read_text())
    assert report["valid"] is False
    assert "package.json" in report["missing_paths"]


def test_frontend_monorepo_contract_excludes_later_phase_outputs() -> None:
    contract_path = Path(__file__).resolve().parents[1] / "config" / "target-monorepo.json"
    directories = set(json.loads(contract_path.read_text())["required_directories"])
    assert "artifacts/security" not in directories
    assert "artifacts/final" not in directories


def test_backend_structure_requires_a_complete_domain(tmp_path: Path) -> None:
    pack = Path(__file__).resolve().parents[1] / "fastapi"
    contract = json.loads((pack / "rules" / "project-structure.json").read_text())
    target = tmp_path / contract["target_root"]
    directories = set(contract["required_directories"])
    for relative in contract["required_paths"]:
        path = target / relative
        if relative in directories:
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("test artifact\n")
    with pytest.raises(RuntimeError, match="requires at least 1 domain"):
        validate_structure(tmp_path, pack, "backend")


@pytest.mark.parametrize("pack_name", ["drf", "fastapi"])
def test_backend_structure_accepts_minimal_generated_domain(tmp_path: Path, pack_name: str) -> None:
    pack = Path(__file__).resolve().parents[1] / pack_name
    prompt = f"Selected framework pack: {pack}"
    _create_pack_structure(tmp_path, prompt)

    report = validate_structure(tmp_path, pack, "backend")

    assert report["valid"] is True
    assert report["missing_path_sets"] == []
    assert report["source_violations"] == []


@pytest.mark.parametrize("pack_name", ["drf", "fastapi"])
def test_backend_structure_accepts_complete_api_capability(tmp_path: Path, pack_name: str) -> None:
    pack = Path(__file__).resolve().parents[1] / pack_name
    prompt = f"Selected framework pack: {pack}"
    _create_pack_structure(tmp_path, prompt)
    contract = json.loads((pack / "rules" / "project-structure.json").read_text())
    domain = (
        tmp_path
        / contract["target_root"]
        / contract["domain_path_pattern"].replace("<domain>", "sample")
    )
    api_group = next(
        group
        for group in contract["conditional_domain_groups"]
        if group["name"] in {"rest-api", "json-api"}
    )
    directories = set(api_group["required_directories"])
    for relative in api_group["required_paths"]:
        candidate = domain / relative
        if relative in directories:
            candidate.mkdir(parents=True, exist_ok=True)
        else:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            candidate.write_text("generated API capability artifact\n")
    naming = contract["module_naming"]
    for package in naming["responsibility_packages"]:
        candidate = domain / package["path"] / "accounts.py"
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text("generated responsibility module\n")

    report = validate_structure(tmp_path, pack, "backend")

    assert (
        api_group["name"]
        in report["active_domain_groups"][
            contract["domain_path_pattern"].replace("<domain>", "sample")
        ]
    )
    assert report["valid"] is True


def test_structure_rejects_ambiguous_non_prd_feature_name(tmp_path: Path) -> None:
    pack = Path(__file__).resolve().parents[1] / "reactjs"
    _create_pack_structure(tmp_path, f"Selected framework pack: {pack}")
    (tmp_path / "PRD.md").write_text(
        "# Todo application\n\nUsers create tasks and receive notifications.\n"
    )
    feature = tmp_path / "apps/frontend/src/features/identity"
    for relative in ("components", "hooks", "tests"):
        (feature / relative).mkdir(parents=True, exist_ok=True)
    for relative in ("schemas.ts", "types.ts"):
        (feature / relative).write_text("export {};\n")

    with pytest.raises(RuntimeError, match="ambiguous-module-name"):
        validate_structure(tmp_path, pack, "frontend")


def test_structure_accepts_feature_name_from_technical_specification(tmp_path: Path) -> None:
    pack = Path(__file__).resolve().parents[1] / "reactjs"
    _create_pack_structure(tmp_path, f"Selected framework pack: {pack}")
    (tmp_path / "PRD.md").write_text("# Contacts\n\nMembers discover other people.\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/TRD.md").write_text("Frontend feature boundary: `member-directory`.\n")
    feature = tmp_path / "apps/frontend/src/features/member-directory"
    feature.mkdir(parents=True)
    assert validate_structure(tmp_path, pack, "frontend")["valid"] is True


def test_structure_accepts_familiar_feature_fallback_and_rejects_oversized_module(
    tmp_path: Path,
) -> None:
    pack = Path(__file__).resolve().parents[1] / "reactjs"
    _create_pack_structure(tmp_path, f"Selected framework pack: {pack}")
    (tmp_path / "PRD.md").write_text("# Todo application\n\nUsers create todo items.\n")
    feature = tmp_path / "apps/frontend/src/features/tasks"
    for relative in ("components", "hooks", "tests"):
        (feature / relative).mkdir(parents=True, exist_ok=True)
    for relative in ("schemas.ts", "types.ts"):
        (feature / relative).write_text("export {};\n")
    component = feature / "components/TaskList.tsx"
    component.write_text("export const TaskList = () => null;\n")

    assert validate_structure(tmp_path, pack, "frontend")["valid"] is True

    component.write_text("\n".join(["// line"] * 251))
    with pytest.raises(RuntimeError, match="oversized-module"):
        validate_structure(tmp_path, pack, "frontend")


@pytest.mark.parametrize("pack_name", ["drf", "fastapi"])
def test_backend_structure_rejects_generic_transport_module_names(
    tmp_path: Path, pack_name: str
) -> None:
    pack = Path(__file__).resolve().parents[1] / pack_name
    _create_pack_structure(tmp_path, f"Selected framework pack: {pack}")
    contract = json.loads((pack / "rules/project-structure.json").read_text())
    domain = (
        tmp_path
        / contract["target_root"]
        / contract["domain_path_pattern"].replace("<domain>", "accounts")
    )
    domain.mkdir(parents=True, exist_ok=True)
    for relative in contract["required_domain_paths"]:
        path = domain / relative
        if relative in set(contract["required_domain_directories"]):
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("domain artifact\n")
    api_group = next(
        group
        for group in contract["conditional_domain_groups"]
        if group["name"] in {"rest-api", "json-api"}
    )
    for relative in api_group["required_paths"]:
        path = domain / relative
        if relative in set(api_group["required_directories"]):
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("api artifact\n")
    packages = contract["module_naming"]["responsibility_packages"]
    for package in packages:
        forbidden = package["forbidden_module_names"][0]
        (domain / package["path"] / forbidden).write_text("generic artifact\n")

    with pytest.raises(RuntimeError, match="generic-filename"):
        validate_structure(tmp_path, pack, "backend")


def test_backend_structure_requires_a_resolved_dependency_lock(tmp_path: Path) -> None:
    pack = Path(__file__).resolve().parents[1] / "fastapi"
    prompt = f"Selected framework pack: {pack}"
    _create_pack_structure(tmp_path, prompt)
    contract = json.loads((pack / "rules" / "project-structure.json").read_text())
    selected_lock = contract["required_path_sets"][0]["alternatives"][0][0]
    (tmp_path / contract["target_root"] / selected_lock).unlink()

    with pytest.raises(RuntimeError, match="missing_sets=.*dependency-lock"):
        validate_structure(tmp_path, pack, "backend")


@pytest.mark.parametrize(
    ("pack_name", "trigger", "expected_missing"),
    [
        ("drf", "views/users.py", "rest-api:serializers/__init__.py"),
        ("fastapi", "routes/users.py", "json-api:schemas/__init__.py"),
    ],
)
def test_backend_conditional_domain_groups_fail_closed(
    tmp_path: Path, pack_name: str, trigger: str, expected_missing: str
) -> None:
    pack = Path(__file__).resolve().parents[1] / pack_name
    prompt = f"Selected framework pack: {pack}"
    _create_pack_structure(tmp_path, prompt)
    contract = json.loads((pack / "rules" / "project-structure.json").read_text())
    domain = (
        tmp_path
        / contract["target_root"]
        / contract["domain_path_pattern"].replace("<domain>", "sample")
    )
    (domain / trigger).parent.mkdir(parents=True, exist_ok=True)
    (domain / trigger).write_text("trigger conditional API capability\n")

    with pytest.raises(RuntimeError, match="structure is invalid"):
        validate_structure(tmp_path, pack, "backend")

    report_path = tmp_path / ".ai" / "evidence" / "structure" / "backend.json"
    report = json.loads(report_path.read_text())
    assert any(expected_missing in value for value in report["missing_domain_paths"])


def _activate_complete_background_tasks(
    project: Path, pack: Path
) -> tuple[dict[str, object], Path]:
    contract = json.loads((pack / "rules" / "project-structure.json").read_text())
    target = project / contract["target_root"]
    domain = target / contract["domain_path_pattern"].replace("<domain>", "sample")
    domain_group = next(
        group
        for group in contract["conditional_domain_groups"]
        if group["name"] == "background-tasks"
    )
    for relative in domain_group["required_paths"]:
        candidate = domain / relative
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text("background task capability\n")
    path_group = next(
        group
        for group in contract["conditional_path_groups"]
        if group["name"] == "background-tasks"
    )
    for relative in path_group["required_paths"]:
        candidate = target / relative
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text("background task infrastructure\n")
    (target / "pyproject.toml").write_text('[project]\ndependencies = ["celery[redis]>=5"]\n')
    (target / ".env.example").write_text("CELERY_BROKER_URL=redis://redis:6379/0\n")
    (target / "compose.yaml").write_text(
        "services:\n"
        "  redis:\n"
        "    image: redis:7\n"
        "  worker:\n"
        "    build: .\n"
        "    command: celery -A app worker\n"
    )
    if contract["framework"] == "django-drf":
        (target / "core/settings/tasks.py").write_text(
            'CELERY_BROKER_URL = env("CELERY_BROKER_URL")\n'
        )
        (target / "core/celery.py").write_text(
            'from celery import Celery\napp = Celery("core")\napp.autodiscover_tasks()\n'
        )
    else:
        (target / "app/worker/config.py").write_text(
            "CELERY_BROKER_URL = settings.CELERY_BROKER_URL\n"
        )
        (target / "app/worker/celery_app.py").write_text(
            "from celery import Celery\n"
            'app = Celery("worker", include=["app.domains.sample.tasks"])\n'
        )
    return contract, target


@pytest.mark.parametrize("pack_name", ["drf", "fastapi"])
def test_backend_background_task_capability_is_complete_and_fail_closed(
    tmp_path: Path, pack_name: str
) -> None:
    pack = Path(__file__).resolve().parents[1] / pack_name
    prompt = f"Selected framework pack: {pack}"
    _create_pack_structure(tmp_path, prompt)
    contract = json.loads((pack / "rules" / "project-structure.json").read_text())
    domain = (
        tmp_path
        / contract["target_root"]
        / contract["domain_path_pattern"].replace("<domain>", "sample")
    )
    (domain / "tasks.py").write_text("task trigger\n")

    with pytest.raises(RuntimeError, match="conditional_missing"):
        validate_structure(tmp_path, pack, "backend")

    _activate_complete_background_tasks(tmp_path, pack)
    report = validate_structure(tmp_path, pack, "backend")

    assert report["active_path_groups"] == ["background-tasks"]
    assert report["missing_source_patterns"] == []
    assert "background-tasks" in next(iter(report["active_domain_groups"].values()))


def test_backend_background_task_capability_requires_redis_dependency(
    tmp_path: Path,
) -> None:
    pack = Path(__file__).resolve().parents[1] / "fastapi"
    prompt = f"Selected framework pack: {pack}"
    _create_pack_structure(tmp_path, prompt)
    _, target = _activate_complete_background_tasks(tmp_path, pack)
    (target / "pyproject.toml").write_text('[project]\ndependencies = ["celery>=5"]\n')

    with pytest.raises(RuntimeError, match="celery-redis-dependency"):
        validate_structure(tmp_path, pack, "backend")


def _activate_complete_backend_realtime(project: Path, pack: Path) -> dict[str, object]:
    contract = json.loads((pack / "rules" / "project-structure.json").read_text())
    target = project / contract["target_root"]
    domain = target / contract["domain_path_pattern"].replace("<domain>", "sample")
    domain_group = next(
        item for item in contract["conditional_domain_groups"] if item["name"] == "realtime"
    )
    for relative in domain_group["required_paths"]:
        path = domain / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("realtime domain artifact\n")
    path_group = next(
        item for item in contract["conditional_path_groups"] if item["name"] == "realtime"
    )
    for relative in path_group["required_paths"]:
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("realtime infrastructure artifact\n")
    (target / ".env.example").write_text("REALTIME_REDIS_URL=redis://redis:6379/1\n")
    (target / "compose.yaml").write_text("services:\n  redis:\n    image: redis:7\n")
    if contract["framework"] == "django-drf":
        (target / "pyproject.toml").write_text(
            '[project]\ndependencies = ["channels", "channels-redis"]\n'
        )
        (target / "core/settings/realtime.py").write_text(
            'BACKEND = "channels_redis.core.RedisChannelLayer"\n'
        )
        (target / "core/routing.py").write_text("ProtocolTypeRouter({})\n")
        (target / "core/asgi.py").write_text("ProtocolTypeRouter({})\n")
    else:
        (target / "pyproject.toml").write_text(
            '[project]\ndependencies = ["websockets", "redis[hiredis]"]\n'
        )
        (target / "app/realtime/config.py").write_text(
            'REALTIME_REDIS_URL = "redis://redis:6379/1"\n'
        )
    return contract


@pytest.mark.parametrize("pack_name", ["drf", "fastapi"])
def test_backend_realtime_capability_and_evidence_fail_closed(
    tmp_path: Path, pack_name: str
) -> None:
    root = Path(__file__).resolve().parents[1]
    pack = root / pack_name
    prompt = f"Selected framework pack: {pack}"
    _create_pack_structure(tmp_path, prompt)
    _activate_complete_backend_realtime(tmp_path, pack)
    structure = validate_structure(tmp_path, pack, "backend")
    schema = root / "schemas" / "realtime-verification.schema.json"

    with pytest.raises(RuntimeError, match="evidence or schema is missing"):
        validate_realtime_evidence(tmp_path, schema, "backend", structure)

    evidence = {
        "version": 1,
        "phase": "backend",
        "transport": "websocket",
        "checks": {
            "authentication": True,
            "authorization": True,
            "protocol_validation": True,
            "payload_and_rate_limits": True,
            "durable_persistence": True,
            "multi_instance": True,
            "redis_recovery": True,
            "slow_consumer": True,
            "graceful_shutdown": True,
        },
        "commands": [{"argv": ["pytest", "tests/realtime"], "cwd": "apps/backend", "exit_code": 0}],
        "verified": True,
    }
    path = tmp_path / ".ai/evidence/realtime/backend.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence))

    assert validate_realtime_evidence(tmp_path, schema, "backend", structure) is not None


@pytest.mark.parametrize(
    ("pack_name", "trigger"),
    [
        ("reactjs", "src/realtime/client.ts"),
        ("nextjs", "lib/realtime/client.ts"),
        ("flutter", "lib/core/realtime/realtime_client.dart"),
    ],
)
def test_client_realtime_capability_fails_closed_when_incomplete(
    tmp_path: Path, pack_name: str, trigger: str
) -> None:
    pack = Path(__file__).resolve().parents[1] / pack_name
    prompt = f"Selected framework pack: {pack}"
    _create_pack_structure(tmp_path, prompt)
    contract = json.loads((pack / "rules" / "project-structure.json").read_text())
    path = tmp_path / contract["target_root"] / trigger
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("WebSocket realtime trigger\n")

    with pytest.raises(RuntimeError, match="conditional_missing"):
        validate_structure(tmp_path, pack, "frontend" if pack_name != "flutter" else "mobile")


@pytest.mark.parametrize(
    ("pack_name", "relative", "source", "rule"),
    [
        (
            "drf",
            "sample/serializers/accounts.py",
            "from sample.services import create_order\n",
            "serializers-do-not-import-services",
        ),
        (
            "fastapi",
            "app/domains/sample/routes/accounts.py",
            "async def create(db):\n    await db.commit()\n",
            "routes-do-not-persist",
        ),
    ],
)
def test_backend_forbidden_source_rules_fail_closed(
    tmp_path: Path, pack_name: str, relative: str, source: str, rule: str
) -> None:
    pack = Path(__file__).resolve().parents[1] / pack_name
    prompt = f"Selected framework pack: {pack}"
    _create_pack_structure(tmp_path, prompt)
    contract = json.loads((pack / "rules" / "project-structure.json").read_text())
    target = tmp_path / contract["target_root"]
    candidate = target / relative
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.write_text(source)

    with pytest.raises(RuntimeError, match="structure is invalid"):
        validate_structure(tmp_path, pack, "backend")

    report_path = tmp_path / ".ai" / "evidence" / "structure" / "backend.json"
    report = json.loads(report_path.read_text())
    assert any(item["rule"] == rule for item in report["source_violations"])


def test_backend_source_rules_ignore_python_comments(tmp_path: Path) -> None:
    pack = Path(__file__).resolve().parents[1] / "fastapi"
    prompt = f"Selected framework pack: {pack}"
    _create_pack_structure(tmp_path, prompt)
    contract = json.loads((pack / "rules" / "project-structure.json").read_text())
    main = tmp_path / contract["target_root"] / "app/main.py"
    main.write_text("# from app.domains.orders import service\n")

    assert validate_structure(tmp_path, pack, "backend")["source_violations"] == []


def test_backend_source_rules_inspect_runtime_configuration_strings(tmp_path: Path) -> None:
    pack = Path(__file__).resolve().parents[1] / "fastapi"
    prompt = f"Selected framework pack: {pack}"
    _create_pack_structure(tmp_path, prompt)
    contract = json.loads((pack / "rules" / "project-structure.json").read_text())
    config = tmp_path / contract["target_root"] / "app/core/config.py"
    config.write_text('DATABASE_URL = "sqlite+aiosqlite:///unsafe.db"\n')

    with pytest.raises(RuntimeError, match="no-sqlite-runtime"):
        validate_structure(tmp_path, pack, "backend")


def test_database_evidence_requires_postgresql_and_complete_checks(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    prompt = f"Selected framework pack: {root / 'fastapi'}"
    _write_database_evidence(tmp_path, prompt)
    schema = root / "schemas" / "database-verification.schema.json"
    assert validate_database_evidence(tmp_path, schema, "fastapi")["verified"] is True

    with pytest.raises(RuntimeError, match="does not match the selected backend"):
        validate_database_evidence(tmp_path, schema, "django-drf")

    evidence_path = tmp_path / ".ai" / "evidence" / "database-verification.json"
    evidence = json.loads(evidence_path.read_text())
    evidence["database"] = "sqlite"
    evidence_path.write_text(json.dumps(evidence))
    with pytest.raises(RuntimeError, match="database verification evidence is invalid"):
        validate_database_evidence(tmp_path, schema, "fastapi")


def test_backend_evidence_requires_runtime_api_transaction_and_security_checks(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    prompt = f"Selected framework pack: {root / 'fastapi'}"
    _create_pack_structure(tmp_path, prompt)
    validate_structure(tmp_path, root / "fastapi", "backend")
    _write_backend_evidence(tmp_path, prompt)
    schema = root / "schemas" / "backend-verification.schema.json"
    assert validate_backend_evidence(tmp_path, schema, "fastapi")["verified"] is True

    with pytest.raises(RuntimeError, match="does not match the selected backend"):
        validate_backend_evidence(tmp_path, schema, "django-drf")

    evidence_path = tmp_path / ".ai" / "evidence" / "backend-verification.json"
    evidence = json.loads(evidence_path.read_text())
    evidence["api"]["authorization_passed"] = False
    evidence_path.write_text(json.dumps(evidence))
    with pytest.raises(RuntimeError, match="backend verification evidence is invalid"):
        validate_backend_evidence(tmp_path, schema, "fastapi")


def test_backend_client_journey_requires_real_openapi_operation(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    prompt = f"Selected framework pack: {root / 'fastapi'}"
    _write_backend_evidence(tmp_path, prompt)
    state = tmp_path / ".ai/state.json"
    state.write_text(json.dumps({"frameworks": {"frontend": "react", "mobile": "unknown"}}))
    schema = root / "schemas/backend-verification.schema.json"
    assert validate_backend_evidence(tmp_path, schema, "fastapi")["verified"] is True

    evidence_path = tmp_path / ".ai/evidence/backend-verification.json"
    evidence = json.loads(evidence_path.read_text())
    evidence["client_journeys"][0]["operation_ids"] = ["uploadPicture"]
    evidence_path.write_text(json.dumps(evidence))
    with pytest.raises(RuntimeError, match="missing from OpenAPI"):
        validate_backend_evidence(tmp_path, schema, "fastapi")

    evidence["client_journeys"][0]["operation_ids"] = ["getAccount"]
    evidence["client_journeys"][0]["action"] = "Upload a profile picture"
    evidence_path.write_text(json.dumps(evidence))
    with pytest.raises(RuntimeError, match="backend verification evidence is invalid"):
        validate_backend_evidence(tmp_path, schema, "fastapi")


def test_client_integration_evidence_is_bound_to_live_backend_and_openapi(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    prompt = f"Selected framework pack: {root / 'fastapi'}"
    _write_backend_evidence(tmp_path, prompt)
    _write_client_integration_evidence(tmp_path, "frontend")
    schema = root / "schemas" / "client-integration-verification.schema.json"
    evidence = validate_client_integration_evidence(
        tmp_path, schema, "frontend", "fastapi"
    )
    assert evidence["journeys"]["fixtures_disabled"] is True

    integration_path = (
        tmp_path / ".ai" / "evidence" / "client-integration" / "frontend.json"
    )
    integration = json.loads(integration_path.read_text())
    integration["dataset_version"] = "identity-journey-v2"
    integration_path.write_text(json.dumps(integration))
    assert validate_client_integration_evidence(
        tmp_path, schema, "frontend", "fastapi"
    )["dataset_version"] == "identity-journey-v2"

    (tmp_path / "docs" / "api" / "openapi.json").write_text(
        json.dumps({"openapi": "3.1.0", "info": {"title": "changed"}})
    )
    with pytest.raises(RuntimeError, match="stale for OpenAPI"):
        validate_client_integration_evidence(tmp_path, schema, "frontend", "fastapi")


def test_backend_evidence_requires_worker_checks_when_background_tasks_are_active(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    prompt = f"Selected framework pack: {root / 'fastapi'}"
    _write_backend_evidence(tmp_path, prompt)
    schema = root / "schemas" / "backend-verification.schema.json"

    evidence_path = tmp_path / ".ai" / "evidence" / "backend-verification.json"
    evidence = json.loads(evidence_path.read_text())
    complete_background_tasks = {
        "required": True,
        "broker": "redis",
        "broker_connection_passed": True,
        "worker_startup_passed": True,
        "enqueue_consume_passed": True,
        "retry_passed": True,
        "idempotency_passed": True,
        "duplicate_delivery_passed": True,
        "outbox_passed": True,
        "dead_letter_passed": True,
        "scheduling_required": False,
        "scheduling_passed": None,
    }
    evidence["background_tasks"] = {"required": True}
    evidence_path.write_text(json.dumps(evidence))
    with pytest.raises(RuntimeError, match="backend verification evidence is invalid"):
        validate_backend_evidence(tmp_path, schema, "fastapi")

    evidence["background_tasks"] = complete_background_tasks
    evidence["checks"].extend(
        {"name": name, "argv": ["true"], "cwd": "apps/backend", "exit_code": 0}
        for name in ("broker", "worker", "tasks")
    )
    evidence_path.write_text(json.dumps(evidence))

    assert validate_backend_evidence(tmp_path, schema, "fastapi")["verified"] is True


def test_rejects_a_fake_screenshot(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "PRD.md").write_text("# Account\n\n- ACC-001 User can view an account.\n")
    screenshot = tmp_path / "fake.png"
    screenshot.write_bytes(b"not a png")
    assert (
        main(
            [
                "init",
                "--project",
                str(tmp_path),
                "--prd",
                "docs/PRD.md",
                "--screenshot",
                "fake.png",
            ]
        )
        == 1
    )
