import os
import re
from typing import Any, Callable, Dict, List, Optional

import click

from stac_check.api_lint import ApiLinter
from stac_check.lint import Linter
from stac_check.logo import logo

__all__ = [
    "cli_message",
    "intro_message",
    "recursive_message",
    "item_collection_message",
    "collections_message",
    "link_asset_message",
]


def link_asset_message(
    link_list: list, type: str, format: str, healthy_msg: bool
) -> None:
    """Prints a list of links or assets and any errors associated with them.

    Args:
        link_list (list): A list of links or assets.
        type (str): The type of link or asset being processed.
        format (str): The format or request being used.
        healthy_msg (bool): Whether to display "No TYPE errors!" or not

    Returns:
        None.
    """
    if len(link_list) > 0:
        click.secho(f"{type.upper()} {format} errors: ", fg="red")
        for asset in link_list:
            click.secho(f"    {asset}")
    elif healthy_msg:
        click.secho(f"No {type.upper()} {format} errors!", fg="green")


def _display_validation_status(linter: Linter) -> None:
    """Display the validation status of the STAC object.

    Args:
        linter: The Linter object containing validation results
    """
    status_color = "green" if linter.valid_stac else "red"
    click.secho(
        f"{linter.asset_type} Passed: {linter.valid_stac}", fg=status_color, bold=True
    )


def _display_schemas(linter: Linter) -> None:
    """Display the schemas that were validated against.

    Args:
        linter: The Linter object containing schema information
    """
    click.secho()
    if hasattr(linter, "pydantic") and linter.pydantic:
        click.secho("Schemas checked: ", fg="blue")
        asset_type = linter.asset_type.capitalize() if linter.asset_type else "Item"
        click.secho(f"    stac-pydantic {asset_type} model")
    elif len(linter.schema) > 0:
        click.secho("Schemas checked: ", fg="blue")
        for schema in linter.schema:
            click.secho(f"    {schema}")
    click.secho()


def _display_best_practices(linter: Linter) -> None:
    """Display best practices messages.

    Args:
        linter: The Linter object containing best practices information
    """
    if linter.best_practices_msg:
        click.secho("\n " + linter.best_practices_msg[0], bg="blue")
        click.secho()
        for message in linter.best_practices_msg[1:]:
            click.secho(message, fg="black")


def _display_geometry_errors(linter: Linter) -> None:
    """Display geometry validation errors.

    Args:
        linter: The Linter object containing geometry error information
    """
    # --fast skips geometry errors display
    if getattr(linter, "fast", False):
        return

    if linter.geometry_errors_msg:
        click.secho("\n " + linter.geometry_errors_msg[0], bg="magenta", fg="black")
        click.secho()
        for message in linter.geometry_errors_msg[1:]:
            click.secho(message, fg="black")


def _display_recursive_validation(linter: Linter) -> None:
    """Display recursive validation status.

    Args:
        linter: The Linter object containing recursive validation information
    """
    if linter.validate_all is True:
        click.secho("\nRecursive validation has passed!", fg="blue")
    elif linter.validate_all is False and linter.recursive:
        click.secho("\nRecursive validation has failed!", fg="red")


def _display_asset_validation(linter: Linter) -> None:
    """Display asset and link validation results.

    Args:
        linter: The Linter object containing asset validation information
    """
    if linter.invalid_asset_format is not None:
        click.secho()
        link_asset_message(linter.invalid_asset_format, "asset", "format", True)

    if linter.invalid_asset_request is not None:
        click.secho()
        link_asset_message(
            linter.invalid_asset_request, "asset", "request", linter.assets_open_urls
        )

    if linter.invalid_link_format is not None:
        click.secho()
        link_asset_message(linter.invalid_link_format, "link", "format", True)

    if linter.invalid_link_request is not None:
        click.secho()
        link_asset_message(linter.invalid_link_request, "link", "request", True)
        click.secho()


def _display_errors(linter: Linter) -> None:
    """Display any validation errors.

    Args:
        linter: The Linter object containing error information
    """
    click.secho()
    if linter.error_type:
        click.secho("\n Validation Errors: ", fg="white", bold=True, bg="black")
        click.secho()
        click.secho("Validation error type: ", fg="red")
        click.secho(f"    {linter.error_type}")
        click.secho()

    if linter.error_msg:
        click.secho("Validation error message: ", fg="red")
        click.secho(f"    {linter.error_msg}")


def _display_additional_info(linter: Linter) -> None:
    """Display additional information about the STAC object.

    Args:
        linter: The Linter object containing STAC data
    """
    click.secho("\n Additional Information: ", bg="green", fg="white")
    click.secho()
    if hasattr(linter, "data") and "links" in linter.data:
        click.secho(f"This object has {len(linter.data['links'])} links", bold=True)
    else:
        click.secho("No links found in the STAC object", bold=True)


def _display_disclaimer() -> None:
    """Display the STAC validation disclaimer."""
    click.secho()
    click.secho(
        "Disclaimer: Schema-based STAC validation may be incomplete and should only be considered as a first indicator of validity.\n"
        "See: https://github.com/radiantearth/stac-spec/discussions/1242"
    )
    click.secho()


_FINDING_HEADERS = ("STAC Best Practices:", "Geometry Validation [BETA]:")


def _real_findings(messages: Optional[List[str]]) -> List[str]:
    """Filter header and blank lines out of a best-practices or
    geometry-errors list so only actual findings remain."""
    return [
        m
        for m in (messages or [])
        if m and m.strip() and m.strip() not in _FINDING_HEADERS
    ]


def _result_id(path: str) -> str:
    """Extract a short display id from a result path — the ``#item`` fragment
    or the last URL segment, with any query string stripped."""
    return path.rsplit("#", 1)[-1].rsplit("/", 1)[-1].split("?", 1)[0]


def _display_path(path: str, base: str = "") -> str:
    """Display a result path relative to the walk root when possible
    (``collections/foo/items/bar``), falling back to a short id.
    The ``#item-id`` convention used internally for items fetched from a
    collection's items listing is rendered as ``/item-id`` — the real
    resolvable URL on a STAC API. For local walks the base is a file, so
    children resolve relative to its parent directory."""
    if base and path == base:
        return "/"
    if base and path.startswith(base + "/"):
        return path.removeprefix(base + "/").replace("#", "/")
    if base and not base.startswith(("http://", "https://")):
        dir_base = os.path.dirname(base)
        if dir_base and path.startswith(dir_base + "/"):
            return path.removeprefix(dir_base + "/").replace("#", "/")
    return _result_id(path)


def _results_base(results: List[Dict[str, Any]]) -> str:
    """The walk root: the first result's path."""
    return results[0].get("path", "") if results else ""


def _normalize_warning_msg(msg: str) -> str:
    """Group key for a warning message: replace single-quoted tokens that
    look like asset ids (they contain a digit, ``.``, ``_`` or ``-``) so
    per-item messages like "Item name 'X-2021.01' should ..." collapse
    into one group. Quoted field names like ``'title'`` stay intact."""
    return re.sub(r"'[^']*[0-9._-][^']*'", "'<id>'", msg)


def _display_fast_validation_summary(
    results: List[Dict[str, Any]],
    total_time: float = 0.0,
    schemas: Optional[List[str]] = None,
    base: str = "",
) -> None:
    """Display a compact validation summary for fast mode with large datasets.

    Args:
        results: List of validation result dictionaries
        total_time: Total validation time in milliseconds
        schemas: List of schemas that were checked
        base: Walk root path for displaying root-relative asset paths
    """
    passed = 0
    failed = []
    error_registry: Dict[str, List[str]] = {}
    best_practices_issues: List[tuple] = []
    geometry_issues: List[tuple] = []

    for result in results:
        if result.get("valid_stac"):
            passed += 1
        else:
            failed.append(result)
            # Group errors by message
            error_msg = result.get("error_message", "Unknown error")
            if error_msg not in error_registry:
                error_registry[error_msg] = []
            # Extract item ID from path
            path = result.get("path", "unknown")
            item_id = _display_path(path, base)
            error_registry[error_msg].append(item_id)

        # Collect best practices issues (filter out empty/base messages)
        best_practices = result.get("best_practices", [])
        if best_practices:
            # Filter out the base string and empty messages
            filtered_practices = [
                msg
                for msg in best_practices
                if msg and msg.strip() and msg.strip() != "STAC Best Practices:"
            ]
            if filtered_practices:
                path = result.get("path", "unknown")
                best_practices_issues.append((path, filtered_practices))

        # Collect geometry errors (filter out empty/base messages)
        geometry_errors = result.get("geometry_errors", [])
        if geometry_errors:
            filtered_geo = [
                msg
                for msg in geometry_errors
                if msg and msg.strip() and msg.strip() != "Geometry Validation [BETA]:"
            ]
            if filtered_geo:
                path = result.get("path", "unknown")
                geometry_issues.append((path, filtered_geo))

    click.secho()
    click.secho("\n Validation Summary", bold=True, bg="black", fg="white")
    click.secho()
    click.secho(f"✅ Passed: {passed}/{len(results)}")

    if len(failed) > 0:
        click.secho(f"❌ Failed: {len(failed)}/{len(results)}", fg="red")

    if total_time > 0:
        click.secho()
        click.secho("⚡ Timing Information:", bold=True, fg="cyan")
        click.secho(f"  Total Validation Time: {total_time:.2f} ms")
        if len(results) > 0:
            avg_time = total_time / len(results)
            click.secho(f"  Average per Object: {avg_time:.3f} ms")

    # Display schemas checked
    if schemas and len(schemas) > 0:
        click.secho()
        click.secho("Schemas checked:", bold=True)
        for schema in schemas:
            click.secho(f"    {schema}")

    # Display grouped errors
    if error_registry:
        click.secho()
        click.secho("\n Validation Errors", bg="red", fg="white")
        click.secho()
        for err_msg, affected_ids in error_registry.items():
            count = len(affected_ids)
            click.secho(f"❌ {err_msg}", fg="red")
            sample_ids = ", ".join(affected_ids[:3])
            if count > 3:
                sample_ids += f" ... (and {count - 3} more)"
            click.secho(
                f"   Affected Items: {count} | Examples: {sample_ids}", fg="red"
            )
            click.secho()

    # Display best practices issues (grouped by message type)
    if best_practices_issues:
        click.secho()
        click.secho("\n Best Practices Warnings", bg="blue", fg="white")
        click.secho()

        # Group best practices by message type (normalize item-specific messages)
        practices_registry: Dict[str, List[str]] = {}
        for path, messages in best_practices_issues:
            # Extract item ID from path
            item_id = _display_path(path, base)
            for msg in messages:
                # Normalize messages that contain item IDs to group them
                # together (id-like quoted tokens become '<id>')
                normalized_msg = _normalize_warning_msg(msg)

                if normalized_msg not in practices_registry:
                    practices_registry[normalized_msg] = []
                practices_registry[normalized_msg].append(item_id)

        # Display grouped best practices
        for practice_msg, affected_ids in practices_registry.items():
            count = len(affected_ids)
            click.secho(f"⚠️  {practice_msg}", fg="blue")
            sample_ids = ", ".join(affected_ids[:3])
            if count > 3:
                sample_ids += f" ... (and {count - 3} more)"
            click.secho(
                f"   Affected Items: {count} | Examples: {sample_ids}", fg="blue"
            )
            click.secho()

    # Display geometry errors (grouped by message type)
    if geometry_issues:
        click.secho()
        click.secho("\n Geometry Validation [BETA]", bg="magenta", fg="black")
        click.secho()

        geometry_registry: Dict[str, List[str]] = {}
        for path, messages in geometry_issues:
            item_id = _display_path(path, base)
            for msg in messages:
                normalized_msg = _normalize_warning_msg(msg.strip())
                if normalized_msg not in geometry_registry:
                    geometry_registry[normalized_msg] = []
                geometry_registry[normalized_msg].append(item_id)

        for geo_msg, affected_ids in geometry_registry.items():
            count = len(affected_ids)
            click.secho(f"⚠️  {geo_msg}", fg="magenta")
            sample_ids = ", ".join(affected_ids[:3])
            if count > 3:
                sample_ids += f" ... (and {count - 3} more)"
            click.secho(
                f"   Affected Items: {count} | Examples: {sample_ids}", fg="magenta"
            )
            click.secho()

    # Recap at the very end so the verdict stays visible after long reports
    click.secho("─" * 40)
    recap = f"✅ Passed: {passed}/{len(results)}"
    if failed:
        recap += f"   ❌ Failed: {len(failed)}/{len(results)}"
    click.secho(recap, fg="green" if not failed else "red", bold=True)
    click.secho()


def _display_validation_summary(
    results: List[Dict[str, Any]],
    verbose: bool = False,
    fast: bool = False,
    total_time: float = 0.0,
    base: str = "",
) -> None:
    """Display a summary of validation results, including warnings and best practice issues.

    Args:
        results: List of validation result dictionaries
        verbose: Whether to show detailed output
        fast: Whether fast mode is enabled (for compact output and timing display)
        total_time: Total validation time in milliseconds (for fast mode)
        base: Walk root path for displaying root-relative asset paths
    """

    passed = 0
    failed = []
    warnings = []
    all_paths = []
    error_registry: Dict[str, List[str]] = {}
    geometry_registry: Dict[str, List[str]] = {}

    for result in results:
        path = result.get("path", "unknown")
        all_paths.append(path)

        # Check for validation status
        if result.get("valid_stac"):
            passed += 1
        else:
            # Group errors by message for fast mode
            error_msg = result.get("error_message", "Unknown error")
            failed.append((path, error_msg))
            if error_msg not in error_registry:
                error_registry[error_msg] = []
            # Extract item ID from path
            item_id = _display_path(path, base)
            error_registry[error_msg].append(item_id)

        # Check for best practice warnings in the result
        best_practices = []
        if result.get("best_practices"):
            best_practices = [
                p
                for p in result["best_practices"]
                if p and p.strip() and p != "STAC Best Practices: "
            ]
        # Also check for best practices in the message if it exists
        elif (
            result.get("message")
            and isinstance(result["message"], dict)
            and result["message"].get("best_practices")
        ):
            best_practices = [
                p
                for p in result["message"]["best_practices"]
                if p and p.strip() and p != "STAC Best Practices: "
            ]

        # Only add to warnings if there are actual messages
        if best_practices:
            warnings.append((path, best_practices))

        # Collect geometry issues grouped by message; identical
        # findings recur across assets so paths are deduplicated
        geometry_msgs = [
            m
            for m in result.get("geometry_errors", [])
            if m and m.strip() and m != "Geometry Validation [BETA]: "
        ]
        for m in geometry_msgs:
            if m not in geometry_registry:
                geometry_registry[m] = []
            shown_path = _display_path(path, base)
            if shown_path not in geometry_registry[m]:
                geometry_registry[m].append(shown_path)

    # Use fast validation summary for fast mode
    if fast:
        # Collect all unique schemas from results
        all_schemas = set()
        for result in results:
            if result.get("schema"):
                all_schemas.update(result.get("schema", []))
        schemas_list = sorted(list(all_schemas)) if all_schemas else None
        _display_fast_validation_summary(results, total_time, schemas_list, base=base)
    else:
        # Standard output for non-fast mode or small datasets
        click.secho("\n Validation Summary", bold=True, bg="black", fg="white")
        click.secho()
        click.secho(f"✅ Passed: {passed}/{len(all_paths)}")

        if failed:
            click.secho(f"❌ Failed: {len(failed)}/{len(all_paths)}", fg="red")
            if verbose:
                click.secho("\nFailed Assets:", fg="red")
                for path, error_msg in failed:
                    click.secho(f"  - {_display_path(path, base)}", fg="red")
                    if error_msg:
                        click.secho(f"      {error_msg}", fg="red")
            else:
                click.secho(
                    "\nFailed Assets (grouped by error; use --verbose for full list):",
                    fg="red",
                )
                for error_msg, item_ids in error_registry.items():
                    click.secho(f"\n❌ {error_msg}", fg="red")
                    examples = ", ".join(item_ids[:3])
                    if len(item_ids) > 3:
                        examples += f" ... (and {len(item_ids) - 3} more)"
                    click.secho(
                        f"   Affected Items: {len(item_ids)} | Examples: {examples}",
                        fg="red",
                    )

        if warnings:
            click.secho(
                f"\n⚠️  Best Practice Warnings ({len(warnings)} assets)", fg="yellow"
            )
            # Group messages that differ only by embedded asset ids so a
            # warning shared by hundreds of assets prints once
            practices_registry: Dict[str, List[str]] = {}
            for path, msgs in warnings:
                item_id = _display_path(path, base)
                for msg in msgs:
                    key = _normalize_warning_msg(msg.strip())
                    practices_registry.setdefault(key, []).append(item_id)
            for practice_msg, ids in practices_registry.items():
                click.secho(f"\n  {practice_msg}", fg="yellow")
                click.secho(f"    Affected Items: {len(ids)}", fg="yellow")
                if verbose:
                    for item_id in ids:
                        click.secho(f"      - {item_id}", fg="yellow")
                else:
                    examples = ", ".join(ids[:3])
                    if len(ids) > 3:
                        examples += f" ... (and {len(ids) - 3} more)"
                    click.secho(f"    Examples: {examples}", fg="yellow")

        if geometry_registry:
            affected = len({p for paths in geometry_registry.values() for p in paths})
            if verbose:
                click.secho(f"\n⚠️  Geometry Issues ({affected} assets)", fg="yellow")
                for msg, paths in geometry_registry.items():
                    click.secho(f"\n  {msg}", fg="yellow")
                    click.secho(f"    Affected: {len(paths)} asset(s)", fg="yellow")
                    for p in paths:
                        click.secho(f"      - {p}", fg="yellow")
            else:
                click.secho(
                    f"\n⚠️  {affected} asset(s) may have geometry issues "
                    "(re-run with --verbose for details)",
                    fg="yellow",
                )

        # Per-type breakdown (items vs collections vs catalogs) when the
        # walk covered more than one kind of object
        type_counts: Dict[str, int] = {}
        for result in results:
            t = (result.get("asset_type") or "other").lower()
            type_counts[t] = type_counts.get(t, 0) + 1
        breakdown = ""
        if len(type_counts) > 1:
            ordered = [
                t for t in ("catalog", "collection", "item") if t in type_counts
            ] + sorted(
                t for t in type_counts if t not in ("catalog", "collection", "item")
            )
            breakdown = (
                " ("
                + ", ".join(
                    f"{type_counts[t]} {t}{'' if type_counts[t] == 1 else 's'}"
                    for t in ordered
                )
                + ")"
            )

        click.secho(f"\n🔍 All {len(all_paths)} Assets Checked{breakdown}")
        if len(all_paths) <= 12:
            for path in all_paths:
                click.secho(f"  - {_display_path(path, base)}")
        elif verbose:
            # verbose mode already listed each asset above — don't repeat
            # thousands of paths in the summary
            click.secho("  (Listed above)", fg="yellow")
        else:
            click.secho("  (Use --verbose to see all assets)", fg="yellow")

        if total_time > 0:
            click.secho()
            click.secho("⚡ Timing Information:", bold=True, fg="cyan")
            click.secho(f"  Total Validation Time: {total_time:.2f} ms")
            if all_paths:
                click.secho(
                    f"  Average per Object: {total_time / len(all_paths):.3f} ms"
                )

        # Recap at the very end so the verdict stays visible after long reports
        click.secho("─" * 40)
        recap = f"✅ Passed: {passed}/{len(all_paths)}"
        if failed:
            recap += f"   ❌ Failed: {len(failed)}/{len(all_paths)}"
        click.secho(recap, fg="green" if not failed else "red", bold=True)

        click.secho()


def _display_validation_results(
    results: List[Dict[str, Any]],
    title: str,
    metadata: Optional[Dict[str, Any]] = None,
    cli_message_func: Optional[Callable[[Linter], None]] = None,
    create_linter_func: Optional[Callable[[Dict[str, Any]], Linter]] = None,
    verbose: bool = False,
    fast: bool = False,
    total_time: float = 0.0,
    base: str = "",
) -> None:
    """Shared helper function to display validation results consistently.

    This function handles the common logic for displaying validation results from
    different sources (item collections, recursive validation, collections, etc.).
    It displays a header with metadata and always ends with a summary. Per-asset
    detail blocks are only shown when ``verbose`` is enabled.

    Args:
        results: List of validation result dictionaries to display
        title: Title to display at the top of the results
        metadata: Optional dictionary of metadata to display (e.g., pages, max-depth)
        cli_message_func: Function to use for displaying validation messages
        create_linter_func: Function to create a Linter instance from a result item
                           Should take a result dict and return a Linter instance
        verbose: Whether to show per-asset detail blocks
        fast: Whether fast mode is enabled (affects summary formatting)
        total_time: Total validation time in milliseconds (for fast mode)
        base: Walk root path; when set it is printed in the header and
            asset paths display relative to it

    Returns:
        None
    """
    if cli_message_func is None:
        cli_message_func = cli_message

    click.secho()
    click.secho(title, bold=True)

    # Display any metadata provided
    if metadata:
        for key, value in metadata.items():
            click.secho(f"{key} = {value}")
    if base:
        # Asset paths below are shown relative to this root
        click.secho(f"Root = {base}")

    click.secho("-------------------------")

    # Per-asset detail requires --verbose; otherwise only the summary
    # is shown. In fast verbose mode with many items, show the first 5
    # then silence.
    show_all_items = not (fast and len(results) > 20)
    items_shown = 0
    max_items_to_show = 5
    # Compact lines show paths relative to the walk root when provided

    for count, msg in enumerate(results) if verbose else ():
        # In fast mode with many items, show only first 5 then silence
        if not show_all_items:
            if items_shown < max_items_to_show:
                _display_compact_result_line(
                    count + 1, msg.get("path", f"(unknown-{count + 1})"), msg, base
                )
            elif items_shown == max_items_to_show:
                click.secho(
                    "... silencing output for remaining items (validating at maximum speed) ...",
                    dim=True,
                )
            items_shown += 1
            continue

        if show_all_items:
            # Get the path or use a fallback
            path = msg.get("path", f"(unknown-{count + 1})")
            # On large walks every asset gets a single line — failures
            # included, since the summary's Failed Assets section carries
            # path + error. Small runs keep the per-asset blocks.
            compact_line = len(results) > 20
            if not compact_line:
                click.secho(f"\n Asset {count + 1}: {path}", bg="white", fg="black")
                click.secho()

            try:
                # Try to create a Linter instance using the provided function
                if create_linter_func:
                    item_linter = create_linter_func(msg)

                    # If create_linter_func returns None (for recursive validation), use fallback
                    if item_linter is None:
                        if compact_line:
                            _display_compact_result_line(count + 1, path, msg, base)
                        else:
                            _display_fallback_message(msg)
                    else:
                        # Set validation status and error info for invalid items
                        if not msg.get("valid_stac", True):
                            item_linter.valid_stac = False
                            item_linter.error_type = msg.get("error_type")
                            item_linter.error_msg = msg.get("error_message")

                        # Ensure best practices are included in the result
                        if (
                            hasattr(item_linter, "best_practices_msg")
                            and item_linter.best_practices_msg
                        ):
                            # Skip the first line which is just the header
                            bp_msgs = [
                                msg
                                for msg in item_linter.best_practices_msg[1:]
                                if msg.strip()
                            ]
                            if bp_msgs:
                                msg["best_practices"] = bp_msgs

                        # Large walks: one line per asset. Small runs:
                        # compact block for passes, full detail for
                        # failures.
                        if compact_line:
                            _display_compact_result_line(count + 1, path, msg, base)
                        elif msg.get("valid_stac", True):
                            _display_validation_status(item_linter)
                            _display_errors(item_linter)
                            _display_best_practices(item_linter)
                            _display_geometry_errors(item_linter)
                        else:
                            cli_message_func(item_linter)
                else:
                    # No linter creation function provided, use fallback
                    _display_fallback_message(msg)
            except Exception as e:
                # Fall back to basic display if creating the Linter fails
                if compact_line:
                    _display_compact_result_line(count + 1, path, msg, base)
                else:
                    _display_fallback_message(msg, e)

            if not compact_line:
                click.secho("-------------------------")
        else:
            items_shown += 1

    # Print the validation disclaimer once per report rather than per asset
    _display_disclaimer()

    # Display summary at the end for better visibility with many items
    _display_validation_summary(
        results, verbose=verbose, fast=fast, total_time=total_time, base=base
    )


def item_collection_message(
    linter: ApiLinter,
    results: Optional[List[Dict[str, Any]]] = None,
    cli_message_func: Optional[Callable[[Linter], None]] = None,
    verbose: bool = False,
) -> None:
    """Displays messages related to the validation of assets in a feature collection.

    This function processes validation results from an ApiLinter and displays them in a
    consistent format. For each item in the collection, it attempts to create a Linter
    instance from the original object data and use cli_message_func for display. If that
    fails, it falls back to a simpler display using _display_fallback_message.

    The function handles both valid and invalid STAC items consistently, ensuring that
    error information, best practices, and geometry errors are displayed appropriately.

    Args:
        linter: An instance of the ApiLinter class that performed the validation.
        results: Optional pre-computed lint results. If None, will call linter.lint_all().
        cli_message_func: The cli_message function to use for item validation.
                         If None, will use the default cli_message from this module.

    Returns:
        None.
    """
    if results is None:
        results = linter.lint_all()

    # In fast mode, use compact display
    if linter.fast:
        schemas = linter.schemas_checked if hasattr(linter, "schemas_checked") else None
        _display_fast_validation_summary(results, linter.total_time, schemas)
        return

    # Define a function to create Linter instances from API results
    def create_api_linter(msg):
        # In fast mode the validation result is displayed directly;
        # otherwise a lint-only Linter gives rich per-asset display
        # without re-validating.
        if linter.fast:
            return None
        if msg.get("original_object"):
            return Linter(
                msg.get("original_object"),
                prevalidated=True,
                geometry=getattr(linter, "geometry", False),
            )
        raise ValueError("No original object available")

    # Display the results using the shared helper
    _display_validation_results(
        results=results,
        title="Item Collection: Validate all assets in a feature collection",
        metadata={"Pages": linter.pages},
        cli_message_func=cli_message_func,
        create_linter_func=create_api_linter,
        verbose=verbose,
        fast=linter.fast,
        total_time=linter.total_time,
    )


def _display_compact_result_line(
    count: int, path: str, msg: Dict[str, Any], base: str = ""
) -> None:
    """Print a one-line result for large verbose walks, with the path
    shown relative to the walk root for context."""
    shown = _display_path(path, base)
    if len(shown) > 110:
        shown = shown[:50] + "…" + shown[-59:]
    if not msg.get("valid_stac", True):
        err = msg.get("error_message") or ""
        if len(err) > 120:
            err = err[:117] + "..."
        click.secho(f"❌ {count}. {shown} — {err}", fg="red")
        return
    n_warn = len(_real_findings(msg.get("best_practices"))) + len(
        _real_findings(msg.get("geometry_errors"))
    )
    warn = f" ({n_warn} warning{'s' if n_warn != 1 else ''})" if n_warn else ""
    click.secho(f"✅ {count}. {shown}{warn}", fg="green")


def _display_fallback_message(
    msg: Dict[str, Any], error: Optional[Exception] = None
) -> None:
    """Display a fallback message when a Linter instance cannot be created.

    This function provides a consistent way to display validation results when
    a proper Linter instance cannot be created. It shows validation status,
    schemas checked, error information, best practices, and geometry errors
    directly from the message dictionary.

    Args:
        msg: The message dictionary from ApiLinter results containing validation info
        error: Optional exception that occurred when trying to create a Linter
    """
    status_color = "green" if msg.get("valid_stac") else "red"
    click.secho(f"Valid: {msg.get('valid_stac')}", fg=status_color)

    schemas = msg.get("schema", [])
    if schemas:
        click.secho("Schemas checked: ", fg="blue")
        for schema in schemas:
            click.secho(f"    {schema}")

    if not msg.get("valid_stac"):
        if msg.get("error_type"):
            click.secho("\nValidation error type: ", fg="red")
            click.secho(f"    {msg.get('error_type')}")

        if msg.get("error_message"):
            click.secho("\nValidation error message: ", fg="red")
            click.secho(f"    {msg.get('error_message')}")

    # Display error information if provided
    if error:
        click.secho(
            f"\nNote: Could not display detailed information. Error: {str(error)}",
            fg="yellow",
        )

    # Display best practices
    bp = msg.get("best_practices", [])
    # Filter out empty strings and the default "STAC Best Practices: " message
    bp = [p for p in bp if p and p.strip() and p != "STAC Best Practices: "]

    if bp:
        click.echo()
        click.secho("\nSTAC Best Practices: ", bg="blue")
        click.echo()
        for practice in bp:
            click.secho(f"    • {practice}", fg="black")
        # Update the best_practices in the message for the summary
        msg["best_practices"] = bp

    # Display geometry errors
    geo = _real_findings(msg.get("geometry_errors"))
    if geo:
        click.secho()
        click.secho("\n Geometry Validation Errors [BETA]: ", bg="magenta", fg="black")
        click.secho()
        for geo_msg in geo:
            click.secho(geo_msg, fg="black")


def collections_message(
    linter: ApiLinter,
    results: Optional[List[Dict[str, Any]]] = None,
    cli_message_func: Optional[Callable[[Linter], None]] = None,
    verbose: bool = False,
    title: str = "Collections: Validate all collections in a STAC API",
) -> None:
    """Displays messages related to the validation of STAC collections from a collections endpoint.

    This function processes validation results from an ApiLinter targeting a collections endpoint
    and displays them in a consistent format. For each collection, it attempts to create a Linter
    instance from the original object data and use cli_message_func for display. If that fails, it
    falls back to a simpler display using _display_fallback_message.

    The function handles both valid and invalid STAC collections consistently, ensuring that
    error information, best practices, and other details are displayed appropriately.

    Args:
        linter: An instance of the ApiLinter class that performed the validation.
        results: Optional pre-computed lint results. If None, will call linter.lint_all().
        cli_message_func: The cli_message function to use for collection validation.
                         If None, will use the default cli_message from this module.

    Returns:
        None.
    """
    if results is None:
        results = linter.lint_all()

    # In fast mode, use compact display
    if linter.fast:
        schemas = linter.schemas_checked if hasattr(linter, "schemas_checked") else None
        _display_fast_validation_summary(results, linter.total_time, schemas)
        return

    # Define a function to create Linter instances from API results
    def create_collection_linter(msg):
        # In fast mode the validation result is displayed directly;
        # otherwise a lint-only Linter gives rich per-asset display
        # without re-validating.
        if linter.fast:
            return None
        if msg.get("original_object"):
            return Linter(
                msg.get("original_object"),
                prevalidated=True,
                geometry=getattr(linter, "geometry", False),
            )
        raise ValueError("No original object available")

    # Display the results using the shared helper
    _display_validation_results(
        results=results,
        title=title,
        metadata={"Pages": linter.pages},
        cli_message_func=cli_message_func,
        create_linter_func=create_collection_linter,
        verbose=verbose,
        fast=linter.fast,
        total_time=linter.total_time,
    )


def recursive_message(
    linter: Linter,
    cli_message_func: Optional[Callable[[Linter], None]] = None,
    verbose: bool = False,
) -> None:
    """Displays messages related to the recursive validation of assets in a collection or catalog.

    This function processes recursive validation results from a Linter and displays them in a
    consistent format. For each asset in the collection or catalog, it attempts to create a new
    Linter instance and use cli_message_func for display. If that fails, it falls back to a
    simpler display using _display_fallback_message.

    The function handles both valid and invalid STAC objects consistently, ensuring that
    error information is displayed appropriately for invalid items.

    Args:
        linter: An instance of the Linter class with recursive validation results.
        cli_message_func: The cli_message function to use for recursive validation.
                         If None, will use the default cli_message from this module.

    Returns:
        None.
    """

    # Define a function to create Linter instances from recursive results.
    # The mapped results carry the already-loaded documents, so a
    # lint-only Linter gives rich per-asset display without re-fetching
    # or re-validating. In fast mode the mapped result is shown directly.
    def create_recursive_linter(msg):
        if linter.fast:
            return None
        obj = msg.get("original_object")
        if not isinstance(obj, dict):
            return None
        return Linter(
            obj,
            config_file=linter.config_file,
            headers=linter.headers,
            geometry=linter.geometry,
            prevalidated=True,
        )

    # Display the results using the shared helper
    _display_validation_results(
        results=linter.validate_all,
        title="Recursive: Validate all assets in a collection or catalog",
        metadata={
            "Max-depth": ("unlimited" if linter.max_depth is None else linter.max_depth)
        },
        cli_message_func=cli_message_func,
        create_linter_func=create_recursive_linter,
        verbose=verbose,
        fast=linter.fast,
        total_time=getattr(linter, "fast_total_time", 0.0),
        base=_results_base(linter.validate_all),
    )

    truncations = getattr(linter, "truncated_lists", [])
    if truncations:
        cap = linter.pages if linter.pages is not None else 1
        click.secho(
            f"\nℹ️  {len(truncations)} paginated list(s) were cut short at the "
            f"--pages cap ({cap} page{'s' if cap != 1 else ''} per list); more "
            "results are available — increase --pages, or use --pages 0 for all pages",
            fg="cyan",
        )


def cli_message(linter: Linter) -> None:
    """Prints various messages about the STAC object being validated.

    This function orchestrates the display of all validation information by calling
    multiple helper display functions in sequence. It shows validation status,
    schemas checked, errors, best practices, geometry errors, and other information.

    Args:
        linter: The `Linter` object containing information about
            the STAC object to be validated.
    """
    _display_validation_status(linter)
    _display_schemas(linter)
    _display_errors(linter)
    _display_best_practices(linter)
    _display_geometry_errors(linter)
    _display_recursive_validation(linter)
    _display_asset_validation(linter)
    _display_additional_info(linter)


def intro_message(linter: Linter) -> None:
    """Prints an introduction message for the stac-check tool.

    The message includes the stac-check logo, the name of the tool, the version
    of the STAC spec being validated, an update message, and the version of the
    stac-validator being used.

    Args:
        linter (object): An instance of the Linter class, which is used to
            obtain the version of the STAC spec being validated, the update
            message, and the version of the stac-validator being used.

    Returns:
        None.
    """
    click.secho(logo, fg="white")

    click.secho("stac-check: STAC spec validation and linting tool", bold=True)

    click.secho()

    if linter.version == "1.1.0":
        click.secho(linter.set_update_message(), fg="green")
    else:
        click.secho(linter.set_update_message(), fg="red")

    click.secho(
        f"\n Validator: stac-valid {linter.validator_version}",
        bold=True,
        bg="black",
        fg="white",
    )

    # Always show validation method
    if hasattr(linter, "pydantic") and linter.pydantic:
        validation_method = "Pydantic"
    else:
        validation_method = "stac-valid FastValidator"

    click.secho(f"\n Validation method: {validation_method}", bg="cyan", fg="white")

    click.secho()
