"""Validate generated targets against selected behavior-pack structure contracts."""

from __future__ import annotations

import hashlib
import io
import re
import tokenize
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from .io import read_json, write_json
from .model import utc_now


def _contract_path(root: Path, relative: str) -> Path:
    if not relative or Path(relative).is_absolute():
        raise RuntimeError(f"framework structure path is unsafe: {relative}")
    candidate = (root / relative).resolve()
    if candidate != root and root not in candidate.parents:
        raise RuntimeError(f"framework structure path escapes target: {relative}")
    return candidate


def _missing_or_wrong_type(
    root: Path, required: list[Any], directories: set[str]
) -> tuple[list[str], list[str]]:
    missing: list[str] = []
    wrong_type: list[str] = []
    for value in required:
        if not isinstance(value, str):
            missing.append("<invalid>")
            continue
        candidate = _contract_path(root, value)
        if not candidate.exists():
            missing.append(value)
        elif value in directories and not candidate.is_dir():
            wrong_type.append(value)
        elif value not in directories and not candidate.is_file():
            wrong_type.append(value)
    return missing, wrong_type


def _missing_path_sets(target: Path, contract: dict[str, Any]) -> list[str]:
    raw_sets = contract.get("required_path_sets", [])
    if not isinstance(raw_sets, list):
        raise RuntimeError("framework required path sets are invalid")
    missing: list[str] = []
    for raw_set in raw_sets:
        if not isinstance(raw_set, dict):
            raise RuntimeError("framework required path set is invalid")
        name = raw_set.get("name")
        alternatives = raw_set.get("alternatives")
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(alternatives, list)
            or not alternatives
        ):
            raise RuntimeError("framework required path set is invalid")
        satisfied = False
        for alternative in alternatives:
            if not isinstance(alternative, list) or not alternative:
                raise RuntimeError(f"framework required path set is invalid: {name}")
            paths = [
                _contract_path(target, relative)
                for relative in alternative
                if isinstance(relative, str)
            ]
            if len(paths) != len(alternative):
                raise RuntimeError(f"framework required path set is invalid: {name}")
            if all(path.is_file() for path in paths):
                satisfied = True
                break
        if not satisfied:
            missing.append(name)
    return missing


def _deployment_ci_paths(project: Path, contract: dict[str, Any]) -> tuple[str, list[str]]:
    providers = contract.get("ci_provider_paths")
    if not isinstance(providers, dict):
        return "", []
    selected_values: set[str] = set()
    for prd_path in (project / "PRD.md", project / "docs" / "PRD.md"):
        if not prd_path.is_file():
            continue
        match = re.search(r"(?im)^CI/CD provider:\s*(.+)$", prd_path.read_text(encoding="utf-8"))
        if match:
            value = match.group(1).strip().lower()
            if value.startswith("github actions"):
                selected_values.add("github-actions")
            elif value.startswith("gitlab ci") or value.startswith("gitlab-ci"):
                selected_values.add("gitlab-ci")
            else:
                raise RuntimeError(f"unsupported CI/CD provider for AWS deployment: {value}")
    if len(selected_values) > 1:
        raise RuntimeError("conflicting CI/CD providers in project PRD files")
    selected = next(iter(selected_values), "github-actions")
    required = providers.get(selected)
    if not isinstance(required, list) or not required or not all(
        isinstance(path, str) and path for path in required
    ):
        raise RuntimeError(f"AWS CI/CD structure contract is invalid for {selected}")
    return selected, required


def _conditional_domain_paths(
    instance: Path, contract: dict[str, Any]
) -> tuple[list[str], list[str], list[str]]:
    raw_groups = contract.get("conditional_domain_groups", [])
    if not isinstance(raw_groups, list):
        raise RuntimeError("framework conditional domain groups are invalid")
    active: list[str] = []
    missing: list[str] = []
    wrong_type: list[str] = []
    for group in raw_groups:
        if not isinstance(group, dict):
            raise RuntimeError("framework conditional domain group is invalid")
        name = group.get("name")
        triggers = group.get("trigger_paths")
        required = group.get("required_paths")
        directories = group.get("required_directories", [])
        if (
            not isinstance(name, str)
            or not isinstance(triggers, list)
            or not all(isinstance(item, str) for item in triggers)
            or not isinstance(required, list)
            or not isinstance(directories, list)
            or not all(isinstance(item, str) for item in directories)
        ):
            raise RuntimeError("framework conditional domain group is invalid")
        if not any(_contract_path(instance, trigger).exists() for trigger in triggers):
            continue
        active.append(name)
        group_missing, group_wrong_type = _missing_or_wrong_type(
            instance, required, set(directories)
        )
        missing.extend(f"{name}:{relative}" for relative in group_missing)
        wrong_type.extend(f"{name}:{relative}" for relative in group_wrong_type)
    return active, missing, wrong_type


def _conditional_path_groups(
    target: Path, contract: dict[str, Any]
) -> tuple[list[str], list[str], list[str], list[dict[str, str]]]:
    raw_groups = contract.get("conditional_path_groups", [])
    if not isinstance(raw_groups, list):
        raise RuntimeError("framework conditional path groups are invalid")
    active: list[str] = []
    missing: list[str] = []
    wrong_type: list[str] = []
    missing_patterns: list[dict[str, str]] = []
    for group in raw_groups:
        if not isinstance(group, dict):
            raise RuntimeError("framework conditional path group is invalid")
        name = group.get("name")
        triggers = group.get("trigger_globs")
        required = group.get("required_paths")
        directories = group.get("required_directories", [])
        patterns = group.get("required_source_patterns", [])
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(triggers, list)
            or not triggers
            or not all(isinstance(item, str) and item for item in triggers)
            or not isinstance(required, list)
            or not isinstance(directories, list)
            or not all(isinstance(item, str) for item in directories)
            or not isinstance(patterns, list)
        ):
            raise RuntimeError("framework conditional path group is invalid")
        triggered = False
        for glob in triggers:
            if Path(glob).is_absolute() or ".." in Path(glob).parts:
                raise RuntimeError(f"framework conditional path glob is unsafe: {name}")
            for candidate in target.glob(glob):
                resolved = candidate.resolve()
                if resolved != target and target not in resolved.parents:
                    raise RuntimeError(f"framework conditional path escapes target: {name}")
                triggered = True
                break
            if triggered:
                break
        if not triggered:
            continue
        active.append(name)
        group_missing, group_wrong_type = _missing_or_wrong_type(target, required, set(directories))
        missing.extend(f"{name}:{relative}" for relative in group_missing)
        wrong_type.extend(f"{name}:{relative}" for relative in group_wrong_type)
        for rule in patterns:
            if not isinstance(rule, dict):
                raise RuntimeError(f"framework required source pattern is invalid: {name}")
            rule_id = rule.get("id")
            globs = rule.get("globs")
            pattern = rule.get("pattern")
            message = rule.get("message")
            ignore_case = rule.get("ignore_case", False)
            if (
                not isinstance(rule_id, str)
                or not rule_id
                or not isinstance(globs, list)
                or not globs
                or not all(isinstance(item, str) and item for item in globs)
                or not isinstance(pattern, str)
                or not pattern
                or not isinstance(message, str)
                or not isinstance(ignore_case, bool)
            ):
                raise RuntimeError(f"framework required source pattern is invalid: {name}")
            flags = re.MULTILINE | (re.IGNORECASE if ignore_case else 0)
            try:
                expression = re.compile(pattern, flags)
            except re.error as error:
                raise RuntimeError(
                    f"framework required source pattern regex is invalid: {rule_id}"
                ) from error
            candidates: set[Path] = set()
            for glob in globs:
                if Path(glob).is_absolute() or ".." in Path(glob).parts:
                    raise RuntimeError(
                        f"framework required source pattern glob is unsafe: {rule_id}"
                    )
                candidates.update(path for path in target.glob(glob) if path.is_file())
            matched = False
            for candidate in candidates:
                resolved = candidate.resolve()
                if resolved != target and target not in resolved.parents:
                    raise RuntimeError(
                        f"framework required source pattern path escapes target: {rule_id}"
                    )
                try:
                    if expression.search(candidate.read_text(encoding="utf-8")):
                        matched = True
                        break
                except UnicodeDecodeError as error:
                    raise RuntimeError(
                        f"framework source file is not UTF-8: {candidate}"
                    ) from error
            if not matched:
                missing_patterns.append({"group": name, "rule": rule_id, "message": message})
    return active, missing, wrong_type, missing_patterns


def _source_violations(target: Path, contract: dict[str, Any]) -> list[dict[str, Any]]:
    raw_rules = contract.get("source_rules", [])
    if not isinstance(raw_rules, list):
        raise RuntimeError("framework source rules are invalid")
    violations: list[dict[str, Any]] = []
    for rule in raw_rules:
        if not isinstance(rule, dict):
            raise RuntimeError("framework source rule is invalid")
        rule_id = rule.get("id")
        globs = rule.get("globs")
        pattern = rule.get("pattern")
        message = rule.get("message")
        ignore_case = rule.get("ignore_case", False)
        scan_strings = rule.get("scan_strings", False)
        if (
            not isinstance(rule_id, str)
            or not isinstance(globs, list)
            or not globs
            or not all(isinstance(item, str) and item for item in globs)
            or not isinstance(pattern, str)
            or not pattern
            or not isinstance(message, str)
            or not isinstance(ignore_case, bool)
            or not isinstance(scan_strings, bool)
        ):
            raise RuntimeError("framework source rule is invalid")
        flags = re.MULTILINE | (re.IGNORECASE if ignore_case else 0)
        try:
            expression = re.compile(pattern, flags)
        except re.error as error:
            raise RuntimeError(f"framework source rule regex is invalid: {rule_id}") from error
        candidates: set[Path] = set()
        for glob in globs:
            if Path(glob).is_absolute() or ".." in Path(glob).parts:
                raise RuntimeError(f"framework source rule glob is unsafe: {rule_id}")
            candidates.update(path for path in target.glob(glob) if path.is_file())
        for candidate in sorted(candidates):
            resolved = candidate.resolve()
            if resolved != target and target not in resolved.parents:
                raise RuntimeError(f"framework source rule path escapes target: {rule_id}")
            try:
                source = candidate.read_text(encoding="utf-8")
            except UnicodeDecodeError as error:
                raise RuntimeError(f"framework source file is not UTF-8: {candidate}") from error
            inspected = source
            if candidate.suffix == ".py":
                try:
                    tokens = []
                    for token in tokenize.generate_tokens(io.StringIO(source).readline):
                        masked = token.type == tokenize.COMMENT or (
                            token.type == tokenize.STRING and not scan_strings
                        )
                        tokens.append(
                            tokenize.TokenInfo(
                                token.type,
                                "" if masked else token.string,
                                token.start,
                                token.end,
                                token.line,
                            )
                        )
                    inspected = tokenize.untokenize(tokens)
                except (IndentationError, tokenize.TokenError) as error:
                    raise RuntimeError(
                        f"framework source file cannot be tokenized: {candidate}"
                    ) from error
            match = expression.search(inspected)
            if match is None:
                continue
            violations.append(
                {
                    "rule": rule_id,
                    "path": candidate.relative_to(target).as_posix(),
                    "line": inspected.count("\n", 0, match.start()) + 1,
                    "message": message,
                }
            )
    return violations


def _domain_instances(target: Path, contract: dict[str, Any]) -> list[Path]:
    pattern = contract.get("domain_path_pattern")
    minimum = contract.get("minimum_domain_instances")
    if not isinstance(pattern, str) or "<domain>" not in pattern or not isinstance(minimum, int):
        return []
    prefix, suffix = pattern.split("<domain>", 1)
    parent = target / prefix.rstrip("/") if prefix else target
    excluded = contract.get("domain_excluded_paths", [])
    if not isinstance(excluded, list) or not all(isinstance(item, str) for item in excluded):
        raise RuntimeError("framework domain exclusions are invalid")
    excluded_paths = {(target / item).resolve() for item in excluded}
    instances = (
        [
            child
            for child in sorted(parent.iterdir())
            if child.is_dir()
            and child.resolve() not in excluded_paths
            and (not suffix or child.as_posix().endswith(suffix))
            and not child.name.startswith((".", "__"))
        ]
        if parent.is_dir()
        else []
    )
    if len(instances) < minimum:
        raise RuntimeError(
            f"generated backend structure requires at least {minimum} domain instance(s)"
        )
    return instances


def _named_module_instances(target: Path, contract: dict[str, Any]) -> list[Path]:
    pattern = contract.get("module_path_pattern")
    if not isinstance(pattern, str) or "<module>" not in pattern:
        return []
    prefix, suffix = pattern.split("<module>", 1)
    parent = target / prefix.rstrip("/") if prefix else target
    if not parent.is_dir():
        return []
    return [
        child
        for child in sorted(parent.iterdir())
        if child.is_dir()
        and (not suffix or child.as_posix().endswith(suffix))
        and not child.name.startswith((".", "__"))
    ]


def _document_mentions_name(document: str, name: str) -> bool:
    candidates = {name.lower().replace("_", "-").replace("-", " ")}
    tokens = candidates.copy()
    for candidate in candidates:
        parts = candidate.split()
        if parts and parts[-1].endswith("s") and len(parts[-1]) > 3:
            tokens.add(" ".join([*parts[:-1], parts[-1][:-1]]))
    return any(re.search(rf"\b{re.escape(token)}\b", document) for token in tokens)


def _module_organization_violations(
    project: Path, target: Path, contract: dict[str, Any], instances: list[Path]
) -> list[dict[str, str]]:
    policy = contract.get("module_naming")
    if policy is None:
        return []
    if not isinstance(policy, dict):
        raise RuntimeError("framework module naming contract is invalid")
    style = policy.get("style")
    ambiguous = policy.get("ambiguous_names", [])
    fallbacks = policy.get("familiar_fallback_names", [])
    packages = policy.get("responsibility_packages", [])
    limits = policy.get("max_lines", [])
    if (
        style not in {"snake_case", "kebab-case"}
        or not isinstance(ambiguous, list)
        or not all(isinstance(item, str) and item for item in ambiguous)
        or not isinstance(fallbacks, list)
        or not all(isinstance(item, str) and item for item in fallbacks)
        or not isinstance(packages, list)
        or not isinstance(limits, list)
    ):
        raise RuntimeError("framework module naming contract is invalid")
    name_pattern = re.compile(
        r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$"
        if style == "snake_case"
        else r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$"
    )
    violations: list[dict[str, str]] = []
    documents = [
        path for directory in (project, project / "docs") for name in ("PRD.md", "TRD.md")
        if (path := directory / name).is_file()
    ]
    specifications = [
        " ".join(re.findall(r"[a-z0-9]+", path.read_text(encoding="utf-8").lower()))
        for path in documents
    ]
    for instance in instances:
        relative_instance = instance.relative_to(target).as_posix()
        documented = any(_document_mentions_name(spec, instance.name) for spec in specifications)
        required_feature_paths = contract.get("required_feature_paths", [])
        if not isinstance(required_feature_paths, list) or not all(
            isinstance(item, str) and item for item in required_feature_paths
        ):
            raise RuntimeError("framework required feature paths are invalid")
        for relative in required_feature_paths:
            expected = instance / relative
            correct_type = expected.is_file() if Path(relative).suffix else expected.is_dir()
            if not correct_type:
                violations.append(
                    {
                        "path": f"{relative_instance}/{relative}",
                        "rule": "incomplete-feature-boundary",
                        "message": (
                            "Every generated feature must include its required ownership "
                            "boundaries."
                        ),
                    }
                )
        if not name_pattern.fullmatch(instance.name):
            violations.append(
                {"path": relative_instance, "rule": "module-name-style", "message": f"Use {style}."}
            )
        if instance.name in ambiguous and specifications and not documented:
            violations.append(
                {
                    "path": relative_instance,
                    "rule": "ambiguous-module-name",
                    "message": (
                        "Use a documented product term or a familiar capability name; architecture "
                        "labels are not product modules."
                    ),
                }
            )
        elif (
            specifications
            and instance.name not in fallbacks
            and not documented
        ):
            violations.append(
                {
                    "path": relative_instance,
                    "rule": "untraceable-module-name",
                    "message": (
                        "Module names must be documented in the PRD or TRD, or use a familiar "
                        "fallback."
                    ),
                }
            )
        for raw in packages:
            if not isinstance(raw, dict):
                raise RuntimeError("framework responsibility package contract is invalid")
            trigger_paths = raw.get("trigger_paths", [])
            package_path = raw.get("path")
            minimum = raw.get("minimum_modules", 1)
            forbidden = raw.get("forbidden_module_names", [])
            extensions = raw.get("extensions", [])
            if (
                not isinstance(package_path, str)
                or not package_path
                or not isinstance(trigger_paths, list)
                or not all(isinstance(item, str) for item in trigger_paths)
                or not isinstance(minimum, int)
                or minimum < 1
                or not isinstance(forbidden, list)
                or not all(isinstance(item, str) for item in forbidden)
                or not isinstance(extensions, list)
                or not all(isinstance(item, str) for item in extensions)
            ):
                raise RuntimeError("framework responsibility package contract is invalid")
            if trigger_paths and not any((instance / item).exists() for item in trigger_paths):
                continue
            package = instance / package_path
            if not package.is_dir():
                violations.append(
                    {
                        "path": f"{relative_instance}/{package_path}",
                        "rule": "responsibility-package",
                        "message": "Split this responsibility into a package.",
                    }
                )
                continue
            modules = [
                path
                for path in package.iterdir()
                if path.is_file()
                and path.name not in {"__init__.py"}
                and (not extensions or path.suffix in extensions)
            ]
            if len(modules) < minimum:
                violations.append(
                    {
                        "path": f"{relative_instance}/{package_path}",
                        "rule": "responsibility-package-empty",
                        "message": "Add responsibility-named modules to this package.",
                    }
                )
            for module in modules:
                if module.name in forbidden:
                    violations.append(
                        {
                            "path": module.relative_to(target).as_posix(),
                            "rule": "generic-filename",
                            "message": (
                                "Name files after a resource, use case, screen, or "
                                "responsibility—not transport direction or a generic layer."
                            ),
                        }
                    )
        for raw in limits:
            if not isinstance(raw, dict):
                raise RuntimeError("framework module line limit is invalid")
            globs = raw.get("globs")
            maximum = raw.get("maximum")
            if (
                not isinstance(globs, list)
                or not all(isinstance(item, str) for item in globs)
                or not isinstance(maximum, int)
            ):
                raise RuntimeError("framework module line limit is invalid")
            for glob in globs:
                for path in instance.glob(glob):
                    lines = (
                        len(path.read_text(encoding="utf-8").splitlines()) if path.is_file() else 0
                    )
                    if lines > maximum:
                        violations.append(
                            {
                                "path": path.relative_to(target).as_posix(),
                                "rule": "oversized-module",
                                "message": (
                                    f"Split by responsibility before exceeding {maximum} lines."
                                ),
                            }
                        )
    return violations


def _framework_scaffold(
    project: Path, pack: Path, contract_name: str
) -> tuple[dict[str, Any], Path, list[str], list[str]]:
    contract = read_json(pack / "rules" / contract_name)
    if not isinstance(contract, dict):
        raise RuntimeError(f"framework structure contract is missing: {pack}")
    target_value = contract.get("target_root")
    required = contract.get("required_paths")
    required_directories = contract.get("required_directories", [])
    if (
        not isinstance(target_value, str)
        or not isinstance(required, list)
        or not isinstance(required_directories, list)
    ):
        raise RuntimeError(f"framework structure contract is invalid: {pack}")
    target = (project / target_value).resolve()
    if target != project and project not in target.parents:
        raise RuntimeError(f"framework target escapes project: {target_value}")
    if not all(isinstance(item, str) for item in required_directories):
        raise RuntimeError("framework required directories are invalid")
    missing, wrong_type = _missing_or_wrong_type(target, required, set(required_directories))
    return contract, target, missing, wrong_type


def validate_framework_scaffold(project: Path, pack: Path) -> None:
    """Check unconditional framework paths before implementation adds feature requirements."""
    _, _, missing, wrong_type = _framework_scaffold(project, pack, "project-structure.json")
    if missing or wrong_type:
        raise RuntimeError(
            f"framework scaffold is incomplete: missing={missing}, wrong_type={wrong_type}"
        )


def validate_structure(
    project: Path, pack: Path, phase: str, contract_name: str = "project-structure.json"
) -> dict[str, Any]:
    contract, target, missing, wrong_type = _framework_scaffold(project, pack, contract_name)
    ci_provider, ci_required = _deployment_ci_paths(project, contract)
    if ci_required:
        ci_missing, ci_wrong_type = _missing_or_wrong_type(target, ci_required, set())
        missing.extend(ci_missing)
        wrong_type.extend(ci_wrong_type)
    missing_path_sets = _missing_path_sets(target, contract)
    (
        active_path_groups,
        missing_conditional_paths,
        wrong_type_conditional_paths,
        missing_source_patterns,
    ) = _conditional_path_groups(target, contract)
    domain_instances: list[str] = []
    missing_domain_paths: list[str] = []
    wrong_type_domain_paths: list[str] = []
    active_domain_groups: dict[str, list[str]] = {}
    instances = _domain_instances(target, contract)
    named_instances = instances or _named_module_instances(target, contract)
    domain_required = contract.get("required_domain_paths", [])
    domain_directories = contract.get("required_domain_directories", [])
    if not isinstance(domain_required, list) or not isinstance(domain_directories, list):
        raise RuntimeError("framework domain structure contract is invalid")
    domain_directory_set = set(domain_directories)
    for instance in instances:
        instance_name = instance.relative_to(target).as_posix()
        domain_instances.append(instance_name)
        for relative in domain_required:
            if not isinstance(relative, str):
                missing_domain_paths.append(f"{instance_name}/<invalid>")
                continue
            candidate = instance / relative
            reported = f"{instance_name}/{relative}"
            if not candidate.exists():
                missing_domain_paths.append(reported)
            elif relative in domain_directory_set and not candidate.is_dir():
                wrong_type_domain_paths.append(reported)
            elif relative not in domain_directory_set and not candidate.is_file():
                wrong_type_domain_paths.append(reported)
        active, conditional_missing, conditional_wrong_type = _conditional_domain_paths(
            instance, contract
        )
        active_domain_groups[instance_name] = active
        missing_domain_paths.extend(
            f"{instance_name}/{relative}" for relative in conditional_missing
        )
        wrong_type_domain_paths.extend(
            f"{instance_name}/{relative}" for relative in conditional_wrong_type
        )
    source_violations = _source_violations(target, contract)
    module_organization_violations = _module_organization_violations(
        project, target, contract, named_instances
    )
    forbidden_matches: list[str] = []
    raw_forbidden = contract.get("forbidden_globs", [])
    if not isinstance(raw_forbidden, list) or not all(
        isinstance(pattern, str) and pattern for pattern in raw_forbidden
    ):
        raise RuntimeError("framework forbidden globs are invalid")
    for pattern in raw_forbidden:
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise RuntimeError(f"framework forbidden glob is unsafe: {pattern}")
        forbidden_matches.extend(
            candidate.relative_to(target).as_posix()
            for candidate in target.glob(pattern)
            if candidate.is_file()
        )
    missing_required_text: list[dict[str, str]] = []
    raw_required_text = contract.get("required_text", {})
    if not isinstance(raw_required_text, dict):
        raise RuntimeError("framework required text contract is invalid")
    if ci_provider:
        provider_text = contract.get("ci_provider_required_text", {})
        if not isinstance(provider_text, dict):
            raise RuntimeError("framework CI/CD required text contract is invalid")
        selected_text = provider_text.get(ci_provider, {})
        if not isinstance(selected_text, dict):
            raise RuntimeError(f"framework CI/CD required text is invalid for {ci_provider}")
        raw_required_text = {**raw_required_text, **selected_text}
    for relative, values in raw_required_text.items():
        if (
            not isinstance(relative, str)
            or not isinstance(values, list)
            or not all(isinstance(value, str) and value for value in values)
        ):
            raise RuntimeError("framework required text contract is invalid")
        path = _contract_path(target, relative)
        content = path.read_text(encoding="utf-8") if path.is_file() else ""
        for value in values:
            if value.lower() not in content.lower():
                missing_required_text.append({"path": relative, "text": value})
    report = {
        "phase": phase,
        "framework": contract.get("framework"),
        "target_root": contract["target_root"],
        "required_paths": contract["required_paths"],
        "ci_provider": ci_provider,
        "ci_required_paths": ci_required,
        "missing_paths": missing,
        "wrong_type_paths": wrong_type,
        "missing_path_sets": missing_path_sets,
        "active_path_groups": active_path_groups,
        "missing_conditional_paths": missing_conditional_paths,
        "wrong_type_conditional_paths": wrong_type_conditional_paths,
        "missing_source_patterns": missing_source_patterns,
        "domain_instances": domain_instances,
        "active_domain_groups": active_domain_groups,
        "missing_domain_paths": missing_domain_paths,
        "wrong_type_domain_paths": wrong_type_domain_paths,
        "source_violations": source_violations,
        "module_organization_violations": module_organization_violations,
        "forbidden_matches": sorted(set(forbidden_matches)),
        "missing_required_text": missing_required_text,
        "valid": not missing
        and not wrong_type
        and not missing_path_sets
        and not missing_conditional_paths
        and not wrong_type_conditional_paths
        and not missing_source_patterns
        and not missing_domain_paths
        and not wrong_type_domain_paths
        and not source_violations
        and not module_organization_violations
        and not forbidden_matches
        and not missing_required_text,
        "checked_at": utc_now(),
    }
    write_json(project / ".ai" / "evidence" / "structure" / f"{phase}.json", report)
    if (
        missing
        or wrong_type
        or missing_path_sets
        or missing_conditional_paths
        or wrong_type_conditional_paths
        or missing_source_patterns
        or missing_domain_paths
        or wrong_type_domain_paths
        or source_violations
        or module_organization_violations
        or forbidden_matches
        or missing_required_text
    ):
        raise RuntimeError(
            f"generated {phase} structure is invalid: missing={missing}, wrong_type={wrong_type}, "
            f"missing_sets={missing_path_sets}, domain_missing={missing_domain_paths}, "
            f"domain_wrong_type={wrong_type_domain_paths}, "
            f"conditional_missing={missing_conditional_paths}, "
            f"conditional_wrong_type={wrong_type_conditional_paths}, "
            f"missing_source_patterns={missing_source_patterns}, "
            f"source_violations={source_violations}, "
            f"module_organization_violations={module_organization_violations}"
            f", forbidden_matches={sorted(set(forbidden_matches))}, "
            f"missing_required_text={missing_required_text}"
        )
    return report


def validate_database_evidence(
    project: Path, schema_path: Path, expected_framework: str
) -> dict[str, Any]:
    evidence_path = project / ".ai" / "evidence" / "database-verification.json"
    evidence = read_json(evidence_path)
    schema = read_json(schema_path)
    if not isinstance(evidence, dict) or not isinstance(schema, dict):
        raise RuntimeError("database verification evidence or schema is missing")
    errors = sorted(
        Draft202012Validator(schema).iter_errors(evidence),
        key=lambda item: list(item.path),
    )
    if errors:
        summaries = [
            f"{'/'.join(map(str, error.path)) or '<root>'}: {error.message}" for error in errors
        ]
        raise RuntimeError(f"database verification evidence is invalid: {summaries}")
    if evidence["framework"] != expected_framework:
        raise RuntimeError("database verification framework does not match the selected backend")
    _reject_secret_evidence(evidence, "database verification")
    return evidence


def validate_deployment_evidence(project: Path, schema_path: Path) -> dict[str, Any]:
    evidence = read_json(project / ".ai" / "evidence" / "deployment" / "readiness.json")
    schema = read_json(schema_path)
    if not isinstance(evidence, dict) or not isinstance(schema, dict):
        raise RuntimeError("deployment readiness evidence or schema is missing")
    errors = sorted(
        Draft202012Validator(schema).iter_errors(evidence),
        key=lambda item: list(item.path),
    )
    if errors:
        summaries = [
            f"{'/'.join(map(str, error.path)) or '<root>'}: {error.message}" for error in errors
        ]
        raise RuntimeError(f"deployment readiness evidence is invalid: {summaries}")
    _reject_secret_evidence(evidence, "deployment readiness")
    return evidence


def _reject_secret_evidence(evidence: dict[str, Any], label: str) -> None:
    forbidden_keys = {"database_url", "dsn", "password", "secret", "token"}
    credential_url = re.compile(r"postgres(?:ql)?(?:\+[^:]*)?://[^/@:]+:[^/@]+@", re.I)

    def inspect(value: Any) -> None:
        if isinstance(value, dict):
            for key, nested in value.items():
                if str(key).lower() in forbidden_keys:
                    raise RuntimeError(f"{label} evidence contains a secret-bearing key")
                inspect(nested)
        elif isinstance(value, list):
            for nested in value:
                inspect(nested)
        elif isinstance(value, str) and credential_url.search(value):
            raise RuntimeError(f"{label} evidence contains connection credentials")

    inspect(evidence)


def validate_backend_evidence(
    project: Path, schema_path: Path, expected_framework: str
) -> dict[str, Any]:
    evidence = read_json(project / ".ai" / "evidence" / "backend-verification.json")
    schema = read_json(schema_path)
    if not isinstance(evidence, dict) or not isinstance(schema, dict):
        raise RuntimeError("backend verification evidence or schema is missing")
    errors = sorted(
        Draft202012Validator(schema).iter_errors(evidence),
        key=lambda item: list(item.path),
    )
    if errors:
        summaries = [
            f"{'/'.join(map(str, error.path)) or '<root>'}: {error.message}" for error in errors
        ]
        raise RuntimeError(f"backend verification evidence is invalid: {summaries}")
    if evidence["framework"] != expected_framework:
        raise RuntimeError("backend verification framework does not match the selected backend")
    state = read_json(project / ".ai" / "state.json", {})
    frameworks = state.get("frameworks", {}) if isinstance(state, dict) else {}
    client_selected = isinstance(frameworks, dict) and any(
        frameworks.get(target, "unknown") != "unknown" for target in ("frontend", "mobile")
    )
    journeys = evidence["client_journeys"]
    if client_selected and not journeys:
        raise RuntimeError("backend verification omitted client action to API coverage")
    openapi = read_json(project / "docs" / "api" / "openapi.json", {})
    paths = openapi.get("paths", {}) if isinstance(openapi, dict) else {}
    operation_ids = {
        operation["operationId"]
        for methods in paths.values() if isinstance(methods, dict)
        for operation in methods.values() if isinstance(operation, dict)
        and isinstance(operation.get("operationId"), str)
    }
    missing = sorted({
        operation_id
        for journey in journeys
        for operation_id in journey["operation_ids"]
        if operation_id not in operation_ids
    })
    if missing:
        raise RuntimeError(f"client journey operations are missing from OpenAPI: {missing}")
    _reject_secret_evidence(evidence, "backend verification")
    return evidence


def validate_client_integration_evidence(
    project: Path, schema_path: Path, phase: str, expected_backend: str
) -> dict[str, Any]:
    evidence_path = project / ".ai" / "evidence" / "client-integration" / f"{phase}.json"
    evidence = read_json(evidence_path)
    schema = read_json(schema_path)
    if not isinstance(evidence, dict) or not isinstance(schema, dict):
        raise RuntimeError(f"{phase} client integration evidence or schema is missing")
    errors = sorted(
        Draft202012Validator(schema).iter_errors(evidence),
        key=lambda item: list(item.path),
    )
    if errors:
        summaries = [
            f"{'/'.join(map(str, error.path)) or '<root>'}: {error.message}" for error in errors
        ]
        raise RuntimeError(f"{phase} client integration evidence is invalid: {summaries}")
    if evidence["phase"] != phase:
        raise RuntimeError(f"{phase} client integration evidence reports the wrong phase")
    if evidence["backend_framework"] != expected_backend:
        raise RuntimeError(f"{phase} client integration backend does not match the selection")

    backend_path = project / ".ai" / "evidence" / "backend-verification.json"
    openapi_path = project / "docs" / "api" / "openapi.json"
    backend = read_json(backend_path)
    if not isinstance(backend, dict) or not openapi_path.is_file():
        raise RuntimeError(f"{phase} client integration inputs are missing")
    expected_backend_hash = hashlib.sha256(backend_path.read_bytes()).hexdigest()
    expected_openapi_hash = hashlib.sha256(openapi_path.read_bytes()).hexdigest()
    if evidence["backend_evidence_sha256"] != expected_backend_hash:
        raise RuntimeError(f"{phase} client integration evidence is stale for the backend")
    if evidence["openapi_sha256"] != expected_openapi_hash:
        raise RuntimeError(f"{phase} client integration evidence is stale for OpenAPI")
    test_data = backend.get("test_data")
    if not isinstance(test_data, dict) or test_data.get("cleanup_passed") is not True:
        raise RuntimeError(f"{phase} client integration backend cleanup is not verified")
    _reject_secret_evidence(evidence, f"{phase} client integration")
    return evidence


def validate_realtime_evidence(
    project: Path, schema_path: Path, phase: str, structure: dict[str, Any]
) -> dict[str, Any] | None:
    active_groups = structure.get("active_path_groups")
    if not isinstance(active_groups, list):
        raise RuntimeError(f"{phase} structure evidence does not report capability groups")
    if "realtime" not in active_groups:
        return None
    evidence = read_json(project / ".ai" / "evidence" / "realtime" / f"{phase}.json")
    schema = read_json(schema_path)
    if not isinstance(evidence, dict) or not isinstance(schema, dict):
        raise RuntimeError(f"{phase} realtime verification evidence or schema is missing")
    errors = sorted(
        Draft202012Validator(schema).iter_errors(evidence),
        key=lambda item: list(item.path),
    )
    if errors:
        summaries = [
            f"{'/'.join(map(str, error.path)) or '<root>'}: {error.message}" for error in errors
        ]
        raise RuntimeError(f"{phase} realtime verification evidence is invalid: {summaries}")
    if evidence["phase"] != phase:
        raise RuntimeError("realtime verification phase does not match generated structure")
    _reject_secret_evidence(evidence, "realtime verification")
    return evidence


def validate_rag_evidence(project: Path, schema_path: Path, phase: str) -> dict[str, Any]:
    evidence = read_json(project / ".ai" / "evidence" / "rag" / f"{phase}.json")
    schema = read_json(schema_path)
    if not isinstance(evidence, dict) or not isinstance(schema, dict):
        raise RuntimeError(f"{phase} RAG verification evidence or schema is missing")
    errors = sorted(
        Draft202012Validator(schema).iter_errors(evidence),
        key=lambda item: list(item.path),
    )
    if errors:
        summaries = [
            f"{'/'.join(map(str, error.path)) or '<root>'}: {error.message}" for error in errors
        ]
        raise RuntimeError(f"{phase} RAG verification evidence is invalid: {summaries}")
    if evidence["phase"] != phase:
        raise RuntimeError("RAG verification phase does not match the current phase")
    for metric in evidence["metrics"]:
        comparison = metric["comparison"]
        value = metric["value"]
        threshold = metric["threshold"]
        satisfied = (
            value >= threshold
            if comparison == ">="
            else value <= threshold
            if comparison == "<="
            else value == threshold
        )
        if not satisfied:
            raise RuntimeError(f"RAG metric does not satisfy its threshold: {metric['name']}")
    if phase == "backend":
        metric_names = [str(metric["name"]).lower() for metric in evidence["metrics"]]
        required_metric_terms = {
            "retrieval quality": ("recall", "mrr", "ndcg"),
            "authorization leakage": (
                "authorization_leakage",
                "acl_leakage",
                "cross_tenant_leakage",
            ),
            "groundedness": ("ground", "faithful"),
            "citation quality": ("citation",),
            "abstention quality": ("abstention",),
            "latency": ("latency", "p95"),
            "cost or usage": ("cost", "usage"),
        }
        for label, terms in required_metric_terms.items():
            if not any(any(term in name for term in terms) for name in metric_names):
                raise RuntimeError(f"backend RAG evidence is missing metric: {label}")
    _reject_secret_evidence(evidence, "RAG verification")
    return evidence


def validate_webscraping_evidence(project: Path, schema_path: Path, phase: str) -> dict[str, Any]:
    evidence = read_json(project / ".ai" / "evidence" / "webscraping" / f"{phase}.json")
    schema = read_json(schema_path)
    if not isinstance(evidence, dict) or not isinstance(schema, dict):
        raise RuntimeError(f"{phase} web-scraping verification evidence or schema is missing")
    errors = sorted(
        Draft202012Validator(schema).iter_errors(evidence),
        key=lambda item: list(item.path),
    )
    if errors:
        summaries = [
            f"{'/'.join(map(str, error.path)) or '<root>'}: {error.message}" for error in errors
        ]
        raise RuntimeError(f"{phase} web-scraping verification evidence is invalid: {summaries}")
    if evidence["phase"] != phase:
        raise RuntimeError("web-scraping verification phase does not match the current phase")
    if not evidence["verified"] or evidence["unresolved_critical"]:
        raise RuntimeError("web-scraping verification is not release-ready")
    for site in evidence["sites"]:
        if site["required_field_accuracy"] < 1 or site["required_field_completeness"] < 1:
            raise RuntimeError(
                f"web-scraping required fields are not exact for site: {site['site']}"
            )
        if site["selector_trials_passed"] != site["selector_trials_total"]:
            raise RuntimeError(f"web-scraping selectors are unstable for site: {site['site']}")
    _reject_secret_evidence(evidence, "web-scraping verification")
    return evidence


def validate_monorepo(
    project: Path, contract_path: Path, *, create_test_directories: bool = False
) -> dict[str, Any]:
    contract = read_json(contract_path)
    if not isinstance(contract, dict):
        raise RuntimeError("target monorepo contract is missing")
    files = contract.get("required_files")
    directories = contract.get("required_directories")
    if not isinstance(files, list) or not isinstance(directories, list):
        raise RuntimeError("target monorepo contract is invalid")
    if create_test_directories:
        # These containers may be empty after a checkout. Test contents and evidence
        # still belong to their existing verification gates.
        for relative in ("tests/contract", "tests/integration", "tests/e2e"):
            if relative not in directories:
                continue
            target = project / relative
            if target.is_symlink() or target.parent.is_symlink():
                continue
            if not target.exists() and (not target.parent.exists() or target.parent.is_dir()):
                target.mkdir(parents=True, exist_ok=True)
    missing_files = [item for item in files if not (project / item).is_file()]
    missing_directories = [item for item in directories if not (project / item).is_dir()]
    report = {
        "valid": not missing_files and not missing_directories,
        "missing_files": missing_files,
        "missing_directories": missing_directories,
        "checked_at": utc_now(),
    }
    write_json(project / ".ai" / "evidence" / "structure" / "monorepo.json", report)
    if missing_files or missing_directories:
        raise RuntimeError(
            "target monorepo structure is incomplete: "
            f"files={missing_files}, directories={missing_directories}"
        )
    return report
