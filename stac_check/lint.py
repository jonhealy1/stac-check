import importlib.metadata
import importlib.resources
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import urljoin

import requests
import yaml
from dotenv import load_dotenv
from stac_validator.utilities import is_url, is_valid_url

load_dotenv()


_http_retries_installed = False


def _install_http_retries() -> None:
    """Retry HTTP 429 (rate limited) on stac-valid's shared adapter.

    Upstream's HTTPAdapter only retries 5xx, so throttled APIs like the
    Copernicus Data Space otherwise fail requests outright. The adapter
    object is mounted on ``HTTP_SESSION`` and on every per-thread
    prefetch session, so one patch covers all document and schema
    fetches. Idempotent; called lazily by :func:`_remote_get`.
    """
    global _http_retries_installed
    if _http_retries_installed:
        return
    from stac_validator.fast_validator import HTTP_SESSION
    from urllib3.util.retry import Retry

    adapter = HTTP_SESSION.get_adapter("https://")
    if adapter is not None:
        adapter.max_retries = Retry(
            total=8,
            backoff_factor=1.0,
            status_forcelist={429, 500, 502, 503, 504},
            respect_retry_after_header=True,
        )
    _http_retries_installed = True


def _remote_get(url: str, **kwargs: Any) -> requests.Response:
    """GET a remote URL through stac-valid's shared, retrying session."""
    from stac_validator.fast_validator import HTTP_SESSION

    _install_http_retries()
    return HTTP_SESSION.get(url, **kwargs)


def _http_head_status(url: str, headers: Dict) -> int:
    """Return the HTTP status code for a URL, reading response headers only.

    Uses a streamed GET (rather than HEAD, which some servers and signed
    URLs reject) and closes before the body downloads.
    """
    resp = _remote_get(url, headers=headers, timeout=15, stream=True)
    try:
        return resp.status_code
    finally:
        resp.close()


# Descending ladder of items page sizes to try when an API rejects the
# requested limit — covers permissive (stac-fastapi), capped (CDSE: 100),
# and strict-validation backends
_ITEMS_LIMIT_STEPS = (10000, 1000, 100, 10)


def _with_items_limit(url: str, limit: int) -> str:
    """Append ``limit=N`` to a bare STAC API ``items`` endpoint URL.

    Servers clamp to their own page-size cap (e.g. CDSE: 100), so asking
    for the common 100-item maximum returns up to 10x more items per
    request than the API default — cutting the request count of a
    recursive walk under rate-limited APIs. ``next`` links already carry
    the parameter, so only the first page needs it.
    """
    from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

    parts = urlparse(url)
    if not parts.path.rstrip("/").endswith("/items"):
        return url
    query = dict(parse_qsl(parts.query))
    if "limit" in query:
        return url
    query["limit"] = str(limit)
    return urlunparse(parts._replace(query=urlencode(query)))


def _is_pre_1_0(data: Dict[str, Any]) -> bool:
    """Return True when a STAC document declares a version below 1.0.0.

    Unparseable or missing versions return False so the validator reports
    its own error rather than a misleading version message. Versions are
    padded to three parts so "1.0" does not sort below "1.0.0".
    """
    version = data.get("stac_version", "") if isinstance(data, dict) else ""
    try:
        parts = [int(p) for p in str(version).split(".")]
        return tuple((parts + [0, 0, 0])[:3]) < (1, 0, 0)
    except (ValueError, AttributeError):
        return False


def _first_error_line(output: str) -> str:
    """Extract the failure reason FastValidator printed to suppressed stdout."""
    for line in output.splitlines():
        if "❌" in line:
            return line.split("❌", 1)[1].strip()
    return ""


def _unsupported_version_message(data: Dict[str, Any], path: str) -> Dict[str, Any]:
    """Build a failed validation message for pre-1.0 STAC documents."""
    version = data.get("stac_version", "")
    return {
        "version": version,
        "path": path,
        "schema": [],
        "valid_stac": False,
        "asset_type": "",
        "validation_method": "stac-valid FastValidator",
        "error_type": "UnsupportedVersionError",
        "error_message": (
            f"STAC version {version} is not supported; stac-check validates "
            "STAC 1.0.0 and later."
        ),
    }


@dataclass
class Linter:
    """A class for linting STAC JSON files and generating validation messages.

    Args:
        item (Union[str, dict]): A URL, file name, or dictionary representing a STAC JSON file.
        config_file (Optional[str], optional): A path to a YAML configuration file. Defaults to None.
        assets (bool, optional): A boolean value indicating whether to validate assets. Defaults to False.
        links (bool, optional): A boolean value indicating whether to validate links. Defaults to False.
        recursive (bool, optional): A boolean value indicating whether to perform recursive validation. Defaults to False.
        max_depth (Optional[int], optional): An optional integer indicating the maximum depth to validate recursively. Defaults to None.
        pages (Optional[int], optional): Maximum number of "next" pages to follow per paginated API list during remote recursive validation. Defaults to None (one page per list); 0 follows every page.
        rps (Optional[float], optional): Maximum remote requests per second during recursive validation; spaces document fetches to stay under API rate limits (e.g. 429 responses). Defaults to None (no throttle).
        items_limit (Optional[int]): Page size requested on remote ``items`` endpoint fetches during recursive validation; servers clamp or are stepped down on 4xx rejection. Defaults to 100; 0 auto-negotiates starting at 10000; None or negative leaves URLs untouched.
        assets_open_urls (bool): Whether to open assets URLs when validating assets. Defaults to True.
        headers (dict): HTTP headers to include in the requests.
        pydantic (bool, optional): A boolean value indicating whether to use pydantic validation. Defaults to False.
        verbose (bool, optional): A boolean value indicating whether to enable verbose output. Defaults to False.
        fast (bool, optional): A boolean value indicating whether to skip linting and geometry checks for maximum validation speed. Defaults to False.
        geometry (bool, optional): A boolean value indicating whether to run geometry coordinate validation checks (coordinate order, definite errors, bbox/geometry match, antimeridian). Defaults to False; also enabled by ``geometry_validation.enabled`` in the config file.
        prevalidated (bool, optional): A boolean value indicating that a dict input was already validated upstream (e.g. as part of a collection validated by FastValidator) so validation can be skipped. Defaults to False.

    Attributes:
        data (dict): A dictionary representing the STAC JSON file.
        message (dict): A dictionary containing the validation message for the STAC JSON file.
        config (dict): A dictionary containing the configuration settings.
        asset_type (str): A string representing the asset type, if one is specified.
        version (str): A string representing the version of the STAC standard used in the STAC JSON file.
        validator_version (str): A string representing the version of the STAC validator used to validate the STAC JSON file.
        validate_all (dict): A dictionary containing the validation message for all STAC JSON files found recursively, if recursive validation was performed.
        valid_stac (bool): A boolean value indicating whether the STAC JSON file is valid.
        error_type (str): A string representing the type of error in the STAC JSON file, if one exists.
        error_msg (str): A string representing the error message in the STAC JSON file, if one exists.
        invalid_asset_format (List[str]): A list of URLs with invalid asset formats, if assets were validated.
        invalid_asset_request (List[str]): A list of URLs with invalid asset requests, if assets were validated.
        invalid_link_format (List[str]): A list of URLs with invalid link formats, if links were validated.
        invalid_link_request (List[str]): A list of URLs with invalid link requests, if links were validated.
        schema (List[str]): A list of the STAC JSON file's JSON schema files.
        object_id (str): A string representing the STAC JSON file's ID.
        file_name (str): A string representing the name of the file containing the STAC JSON data.
        best_practices_msg (str): A string representing best practices messages for the STAC JSON file.
        geometry_errors_msg (str): A string representing geometry-related error messages for the STAC JSON file.

    Methods:
        parse_config(config_file: Optional[str] = None) -> Dict:
            Parses a YAML configuration file and returns a dictionary with the configuration settings.

        def get_asset_name(self, file: Union[str, Dict] = None) -> str:
            Returns the name of a file.

        load_data(self, file: Union[str, Dict]) -> Dict:
            Loads a STAC JSON file from a URL or file path and returns a dictionary representation.

        validate_file(self, file: Union[str, dict]) -> Dict[str, Any]:
            Validates a STAC JSON file and returns a dictionary with the validation message.

        recursive_validation(self, file: Union[str, Dict[str, Any]]) -> Union[str, List[Dict]]:
            Validates a STAC JSON file recursively and returns a dictionary with the validation message.

        set_update_message(self) -> str:
            Sets a message regarding the recommended version of the STAC JSON file standard.

        check_links_assets(self, num_links: int, url_type: str, format_type: str) -> List[str]:
            Checks whether the STAC JSON file has links or assets with invalid formats or requests.

        check_error_type(self) -> str:
            Checks whether the STAC JSON file has an error type.

        check_error_message(self) -> str:
            Checks whether the STAC JSON file has an error message.

        def check_summaries(self) -> bool:
            Checks whether the STAC JSON file has summaries.

        check_bloated_links(self, max_links: Optional[int] = 20) -> bool:
            Checks whether the STAC JSON file has bloated links.

        check_bloated_metadata(self, max_properties: Optional[int] = 20) -> bool:
            Checks whether the STAC JSON file has bloated metadata.

        check_datetime_null(self) -> bool:
            Checks whether the STAC JSON file has a null datetime.

        check_unlocated(self) -> bool:
            Checks whether the STAC JSON file has unlocated items.

        check_geometry_null(self) -> bool:
            Checks whether the STAC JSON file has a null geometry.

        check_searchable_identifiers(self) -> bool:
            Checks whether the STAC JSON file has searchable identifiers.

        check_bbox_antimeridian(self) -> bool:
            Checks if a bbox that crosses the antimeridian is correctly formatted.

        check_percent_encoded(self) -> bool:
            Checks whether the STAC JSON file has percent-encoded characters.

        check_thumbnail(self) -> bool:
            Checks whether the STAC JSON file has a thumbnail.

        check_links_title_field(self) -> bool:
            Checks whether the STAC JSON file has a title field in its links.

        check_links_self(self) -> bool:
            Checks whether the STAC JSON file has a self link.

        check_item_id_file_name(self) -> bool:
            Checks whether the filename of an Item conforms to the STAC specification.

        check_catalog_file_name(self) -> str:
            Checks whether the filename of a Catalog or Collection conforms to the STAC specification.

        create_best_practices_dict(self) -> Dict[str, Any]:
            Creates a dictionary with best practices recommendations for the STAC JSON file.

        create_best_practices_msg(self) -> List[str]:
            Creates a message with best practices recommendations for the STAC JSON file.

        create_geometry_errors_msg(self) -> List[str]:
            Creates a message with geometry-related error messages for the STAC JSON file.
    """

    item: Union[str, Dict]
    config_file: Optional[str] = None
    assets: bool = False
    links: bool = False
    recursive: bool = False
    max_depth: Optional[int] = None
    pages: Optional[int] = None
    rps: Optional[float] = None
    items_limit: Optional[int] = 100
    assets_open_urls: bool = True
    headers: Dict = field(default_factory=dict)
    pydantic: bool = False
    verbose: bool = False
    fast: bool = False
    geometry: bool = False
    prevalidated: bool = False

    def __post_init__(self):
        # Check if pydantic validation is requested but not installed
        if self.pydantic:
            try:
                importlib.import_module("stac_pydantic")
            except ImportError:
                import warnings

                warnings.warn(
                    "stac-pydantic is not installed. Pydantic validation will be disabled. "
                    "Install it with: pip install stac-check[pydantic]",
                    UserWarning,
                    stacklevel=2,
                )
                self.pydantic = False

        self.data = self.load_data(self.item)
        if self.recursive and isinstance(self.item, str):
            # run_recursive() already validates the root document, so reuse
            # its result instead of fetching and validating it a second time
            self.validate_all = self.recursive_validation(self.item)
            root = self.validate_all[0] if self.validate_all else None
            self.message = (
                dict(root) if isinstance(root, dict) else self.validate_file(self.item)
            )
        else:
            self.message = self.validate_file(self.item)
            self.validate_all = self.recursive_validation(self.item)
        self.config = self.parse_config(self.config_file)
        if self.geometry:
            gv = self.config.get("geometry_validation")
            if not isinstance(gv, dict):
                gv = {}
                self.config["geometry_validation"] = gv
            gv["enabled"] = True

        from .utilities import determine_asset_type

        # Set message fields using the get_message_field method
        self.asset_type = self.get_message_field("asset_type")

        # If asset_type is not in message, determine it from the data
        if self.asset_type == "" and isinstance(self.data, dict):
            self.asset_type = determine_asset_type(self.data)

        self.version = self.get_message_field("version")
        self.valid_stac = self.get_message_field("valid_stac")

        self.validator_version = importlib.metadata.distribution("stac-valid").version

        # Set error and info fields
        self.error_type = self.get_message_field("error_type")
        self.error_msg = self.get_message_field("error_message")
        # Link/asset href checks are engine-independent; run them here and
        # attach the same *_validated structure StacValidate produced so
        # display code stays unchanged.
        if self.links:
            self.message["links_validated"] = self._validate_hrefs("links")
        if self.assets:
            self.message["assets_validated"] = self._validate_hrefs("assets")
        self.invalid_asset_format = (
            self.check_links_assets(10, "assets", "format") if self.assets else None
        )
        self.invalid_asset_request = (
            self.check_links_assets(10, "assets", "request") if self.assets else None
        )
        self.invalid_link_format = (
            self.check_links_assets(10, "links", "format") if self.links else None
        )
        self.invalid_link_request = (
            self.check_links_assets(10, "links", "request") if self.links else None
        )
        self.schema = self.message["schema"] if "schema" in self.message else []
        self.object_id = self.data["id"] if "id" in self.data else ""
        self.file_name = self.get_asset_name(self.item)
        self.best_practices_msg = self.create_best_practices_msg()
        self.geometry_errors_msg = self.create_geometry_errors_msg()

        # Extract timing information from FastValidator if available
        self.fast_setup_time = self.get_message_field("fast_setup_time")
        self.fast_exec_time = self.get_message_field("fast_exec_time")

    @staticmethod
    def parse_config(config_file: Optional[str] = None) -> Dict:
        """Parse the configuration file for STAC checks.

        The method first looks for a file path specified in the `STAC_CHECK_CONFIG`
        environment variable. If the variable is defined, the method loads the
        YAML configuration file located at that path. Otherwise, it loads the default
        configuration file packaged with the `stac-check` module.

        If `config_file` is specified, the method also loads the YAML configuration
        file located at that path and merges its contents with the default or
        environment-based configuration.

        Args:
            config_file (str): The path to the YAML configuration file.

        Returns:
            A dictionary containing the parsed configuration values.

        Raises:
            IOError: If `config_file` is specified but cannot be read.
            yaml.YAMLError: If any YAML syntax errors occur while parsing the
                configuration file(s).
        """
        default_config_file = os.getenv("STAC_CHECK_CONFIG")
        if default_config_file:
            with open(default_config_file) as f:
                default_config = yaml.load(f, Loader=yaml.FullLoader)
        else:
            config_file_path = importlib.resources.files("stac_check").joinpath(
                "stac-check.config.yml"
            )
            with importlib.resources.as_file(config_file_path) as path:
                with open(path) as f:
                    default_config = yaml.load(f, Loader=yaml.FullLoader)

        if config_file:
            with open(config_file) as f:
                config = yaml.load(f, Loader=yaml.FullLoader)
            # Merge one level deep so a partial section (e.g. only
            # geometry_validation.enabled) doesn't drop the other keys
            for key, value in config.items():
                if isinstance(value, dict) and isinstance(
                    default_config.get(key), dict
                ):
                    default_config[key].update(value)
                else:
                    default_config[key] = value

        return default_config

    def get_asset_name(self, file: Union[str, Dict] = None) -> str:
        """Extracts the name of an asset from its file path or from a STAC item asset dictionary.

        Args:
            file (Union[str, dict], optional): A string representing the file path to the asset or a dictionary representing the
                asset as specified in a STAC item's `assets` property.

        Returns:
            A string containing the name of the asset.

        Raises:
            TypeError: If the input `file` is not a string or a dictionary.
        """
        if isinstance(file, str):
            return os.path.basename(file).split(".")[0]
        else:
            return file.get("id", "")

    def load_data(self, file: Union[str, Dict]) -> Dict:
        """Loads JSON data from a file or URL.

        Args:
            file (Union[str, Dict]): A string representing the path to a JSON file or a dictionary containing the JSON data.

        Returns:
            A dictionary containing the loaded JSON data.

        Raises:
            TypeError: If the input `file` is not a string or dictionary.
            ValueError: If `file` is a string that doesn't represent a valid URL or file path.
            requests.exceptions.RequestException: If there is an error making a request to a URL.
            JSONDecodeError: If the JSON data cannot be decoded.
            FileNotFoundError: If the specified file cannot be found.
        """

        if isinstance(file, str):
            if is_valid_url(file):
                resp = _remote_get(file, headers=self.headers, timeout=30)
                try:
                    data = resp.json()
                except json.JSONDecodeError:
                    # An error status with a non-JSON body (e.g. a WAF
                    # 429 page) should surface as an HTTP error, not a
                    # misleading "invalid JSON"; error responses that DO
                    # carry JSON keep legacy parse-and-validate behavior
                    resp.raise_for_status()
                    raise
            else:
                with open(file) as json_file:
                    data = json.load(json_file)
            return data
        else:
            return file

    @contextmanager
    def _fast_validator_context(self):
        """Suppress FastValidator's progress and summary output.

        FastValidator prints liberally to stdout; capture it for the
        duration of a run so consumers can opt into quiet output while
        still recovering printed error details when needed.

        FastValidator sends ``headers`` per-request for document fetches,
        but upstream's module-level ``fetch_schema`` has no headers
        parameter — it issues bare ``HTTP_SESSION.get`` calls. Custom
        headers are therefore also applied to the shared session for the
        duration of the run and restored afterwards, so STAC/extension
        schema fetches honor ``--header`` too.
        """
        import io
        import sys

        from stac_validator.fast_validator import HTTP_SESSION

        old_stdout = sys.stdout
        captured = io.StringIO()
        sys.stdout = captured
        original_headers = None
        if self.headers:
            original_headers = dict(HTTP_SESSION.headers)
            HTTP_SESSION.headers.update(self.headers)
        try:
            yield captured
        finally:
            sys.stdout = old_stdout
            if original_headers is not None:
                HTTP_SESSION.headers.clear()
                HTTP_SESSION.headers.update(original_headers)

    def validate_file(self, file: Union[str, dict]) -> Dict[str, Any]:
        """Validates the given file path or STAC dictionary against the validation schema.

        Args:
            file (Union[str, dict]): A string representing the file path to the STAC file or a dictionary representing the STAC
                item.

        Returns:
            A dictionary containing the results of the validation, including the status of the validation and any errors
            encountered.

        Raises:
            ValueError: If `file` is not a valid file path or STAC dictionary.
        """
        # Skip validation for dicts that were already validated upstream
        # (e.g. objects linted from a recursive run) and only run linting
        if self.prevalidated and isinstance(file, dict):
            return {
                "valid_stac": True,
                "asset_type": "",
                "version": file.get("stac_version", ""),
                "validation_method": "stac-valid FastValidator",
                "error_type": "",
                "error_message": "",
            }

        data = file if isinstance(file, dict) else self.data
        path = file if isinstance(file, str) else ""
        if isinstance(data, dict) and _is_pre_1_0(data):
            return _unsupported_version_message(data, path)

        # --pydantic swaps the validator for stac-pydantic models, matching
        # StacValidate's pydantic semantics
        if self.pydantic:
            return self._pydantic_validate(data, path=path)

        if not isinstance(file, (str, dict)):
            raise ValueError("Input must be a file path or STAC dictionary.")

        from stac_validator.fast_validator import FastValidator

        with self._fast_validator_context() as captured:
            fast_validator = FastValidator(
                file if isinstance(file, str) else "in-memory",
                quiet=False,
                headers=self.headers or None,
            )
            if isinstance(file, dict):
                fast_validator.run_dict(file)
            else:
                fast_validator.run()

        # FastValidator.message is a list with one dict containing all
        # validation info
        fv_msg = {}
        if hasattr(fast_validator, "message"):
            if (
                isinstance(fast_validator.message, list)
                and len(fast_validator.message) > 0
            ):
                fv_msg = fast_validator.message[0]
            elif isinstance(fast_validator.message, dict):
                fv_msg = fast_validator.message

        # Extract error message from the first error if any
        error_message = ""
        if not fast_validator.valid:
            if "errors" in fv_msg:
                errors = fv_msg.get("errors", [])
                if errors and len(errors) > 0:
                    error_message = errors[0].get("error_message", "")
            # run_dict() reports early-return failures on the message itself
            if not error_message:
                error_message = fv_msg.get("error_message", "")
            # run() early-returns on load or type-detection failures
            # without populating message; recover the reason it printed
            # before stdout was suppressed
            if not error_message:
                error_message = _first_error_line(captured.getvalue()) or (
                    f"Failed to validate {file if isinstance(file, str) else 'input'}"
                )

        from .utilities import determine_asset_type

        # Convert FastValidator result to StacValidate message format
        return {
            "valid_stac": fast_validator.valid,
            "asset_type": (
                determine_asset_type(data) if isinstance(data, dict) else ""
            ),
            "path": fv_msg.get("path", path),
            "version": (
                self.data.get("stac_version", "") if isinstance(self.data, dict) else ""
            ),
            "validation_method": "stac-valid FastValidator",
            "error_type": ("FastValidationError" if not fast_validator.valid else ""),
            "error_message": error_message,
            "schema": fv_msg.get("schemas_checked", []),
            "fast_setup_time": fv_msg.get("setup_time_ms", ""),
            "fast_exec_time": fv_msg.get("execution_time_ms", ""),
            "valid_objects": fv_msg.get("valid_objects", 0),
            "invalid_objects": fv_msg.get("invalid_objects", 0),
            "schemas_checked": fv_msg.get("schemas_checked", []),
            "errors": fv_msg.get("errors", []),
        }

    def recursive_validation(
        self, file: Union[str, Dict[str, Any]]
    ) -> Union[str, List[Dict]]:
        """Recursively validate a STAC item or catalog file and its child items.

        Args:
            file (Union[str, Dict[str, Any]]): A string representing the file path to the STAC item or catalog, or a
                dictionary representing the STAC item or catalog.

        Returns:
            A list of validation result dictionaries when recursive
            validation is enabled, otherwise a message string.

        Raises:
            TypeError: If the input `file` is not a string or a dictionary.
        """
        if self.recursive:
            if isinstance(file, str):
                return self._fast_recursive_validation(file)
            import warnings

            warnings.warn(
                "Recursive traversal is not supported for in-memory "
                "dictionaries; only the document itself is validated.",
                UserWarning,
                stacklevel=4,
            )
            return [self.validate_file(file)]
        else:
            return "Recursive validation is disabled."

    def _fast_recursive_validation(self, file: str) -> List[Dict]:
        """Recursively validate a catalog and its children using FastValidator."""
        import sys
        import threading

        from stac_validator.fast_validator import FastValidator

        class _RecursiveFastValidator(FastValidator):
            """FastValidator plus stac-check's recursive-mode policy and UX.

            stac-valid 4.7 handles URL resolution, depth-capped fetching,
            ``next``/``catalogs``/``collections`` traversal, page caps, and
            result→document indexing natively (``max_depth``, ``max_pages``,
            ``truncated_endpoints``, ``keep_documents``/``loaded_objects``).
            This subclass adds only the stderr progress line and stac-check's
            rejection of pre-1.0 documents.
            """

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                # Objects encountered by the walk, for the stderr progress line
                self._checked_count = 0
                # Remote fetch count, for the progress line
                self._fetch_count = 0
                # Serializes stderr writes from prefetch worker threads
                self._progress_lock = threading.Lock()
                # Page size to request on remote items endpoints; set
                # from Linter.items_limit (negative = leave URLs
                # untouched, 0 = auto-negotiate from _ITEMS_LIMIT_STEPS[0])
                self._items_limit = -1
                # Minimum seconds between remote document fetches, shared
                # across prefetch workers; set from Linter.rps (0 = off)
                self._min_interval = 0.0
                self._rate_lock = threading.Lock()
                self._next_slot = 0.0
                # Seconds to wait when the adapter's own retries are
                # exhausted by sustained rate limiting, and how many
                # times to retry the whole document fetch at this level
                self._rate_limit_backoff = 60.0
                self._rate_limit_attempts = 5

            def _write_progress(self, text: str) -> None:
                """Overwrite the stderr status line, capped to a safe width.

                Called from prefetch worker threads too — the lock keeps
                one writer per redraw, last writer wins.
                """
                with self._progress_lock:
                    sys.stderr.write("\r" + text[:80].ljust(80))
                    sys.stderr.flush()

            def _throttle(self) -> None:
                """Space remote fetches to at least _min_interval seconds.

                Each call claims the next free slot under the lock, then
                sleeps outside it, so aggregate request rate stays under
                the cap no matter how many prefetch workers are active.
                """
                if self._min_interval <= 0:
                    return
                with self._rate_lock:
                    slot = max(time.monotonic(), self._next_slot)
                    self._next_slot = slot + self._min_interval
                delay = slot - time.monotonic()
                if delay > 0:
                    time.sleep(delay)

            def _load_json_resource(self, resource_path: str) -> Dict[str, Any]:
                original_path = resource_path
                limit_to_try: Optional[int] = None
                if resource_path.startswith("http"):
                    self._throttle()
                    # Remote fetches are the slow part of a walk — keep the
                    # status line alive from prefetch worker threads too,
                    # since prefetch is where most fetches actually happen.
                    self._fetch_count += 1
                    if self._items_limit >= 0:
                        # Ask items endpoints for the largest page the API
                        # will serve — fewer fetches under a request quota.
                        # 0 = auto-negotiate, starting at the top of the
                        # ladder and stepping down on 4xx rejections
                        start = self._items_limit or _ITEMS_LIMIT_STEPS[0]
                        rewritten = _with_items_limit(resource_path, start)
                        if rewritten != resource_path:
                            limit_to_try = start
                            resource_path = rewritten
                    label = (
                        resource_path
                        if len(resource_path) <= 60
                        else "…" + resource_path[-59:]
                    )
                    self._write_progress(f"Fetching #{self._fetch_count}… {label}")
                attempts = 0
                while True:
                    try:
                        result = super()._load_json_resource(resource_path)
                    except requests.exceptions.RetryError as e:
                        # requests reports exhausted retries as RetryError;
                        # the inner reason string names the status code
                        if "429" not in str(e):
                            raise
                        last_error: requests.exceptions.RequestException = e
                    except requests.exceptions.HTTPError as e:
                        status = e.response.status_code if e.response is not None else 0
                        if status == 429:
                            last_error = e
                        elif limit_to_try is not None and 400 <= status < 500:
                            # The API rejected our page size — step down
                            # the ladder, then retry without any limit
                            smaller = next(
                                (s for s in _ITEMS_LIMIT_STEPS if s < limit_to_try),
                                None,
                            )
                            limit_to_try = smaller
                            resource_path = (
                                _with_items_limit(original_path, smaller)
                                if smaller is not None
                                else original_path
                            )
                            continue
                        else:
                            raise
                    else:
                        if limit_to_try is not None:
                            # Remember the largest working page size so
                            # later items fetches skip the probe
                            self._items_limit = limit_to_try
                        return result
                    if attempts >= self._rate_limit_attempts:
                        raise last_error
                    attempts += 1
                    self._write_progress(
                        f"Rate limited — retrying in"
                        f" {self._rate_limit_backoff:.0f}s… {label}"
                    )
                    time.sleep(self._rate_limit_backoff)

            def _validate_recursive(
                self,
                data,
                file_path,
                results,
                visited,
                is_api=False,
                collection_id=None,
                prefetched_resources=None,
                depth=0,
                *args,
                **kwargs,
            ):
                # Tolerate upstream adding parameters to this private
                # method within the pinned stac-valid range
                if self.max_depth is not None and depth >= self.max_depth:
                    return
                if self._limit_reached(results):
                    return
                self._checked_count += 1
                self._write_progress(
                    f"Validating… {self._checked_count} objects checked"
                )
                if _is_pre_1_0(data):
                    # Report a clear error instead of letting get_validator
                    # fail on schemas.stacspec.org, which does not host
                    # pre-1.0 schemas. Do not descend into its children.
                    results.append(
                        {
                            "path": file_path,
                            "id": data.get("id", "unknown"),
                            "valid_stac": False,
                            "stac_type": str(data.get("type", "unknown")).lower(),
                            "stac_version": data.get("stac_version", ""),
                            "error_type": "UnsupportedVersionError",
                            "error_message": (
                                f"STAC version {data.get('stac_version', '')} "
                                "is not supported; stac-check validates "
                                "STAC 1.0.0 and later."
                            ),
                        }
                    )
                    return
                super()._validate_recursive(
                    data,
                    file_path,
                    results,
                    visited,
                    is_api,
                    collection_id=collection_id,
                    prefetched_resources=prefetched_resources,
                    depth=depth,
                    *args,
                    **kwargs,
                )

        start_time = time.perf_counter()
        with self._fast_validator_context() as captured:
            fast_validator = _RecursiveFastValidator(
                file,
                quiet=False,
                # max_depth<=0 means unlimited here; upstream's 0 or
                # negative would exclude the root itself
                max_depth=(
                    self.max_depth if self.max_depth and self.max_depth > 0 else None
                ),
                keep_documents=True,
                headers=self.headers or None,
                # Default: first page of each paginated list; --pages N
                # overrides, --pages 0 consumes every page (upstream
                # max_pages=0). Local walks ignore pagination links anyway.
                max_pages=(
                    0
                    if self.pages == 0
                    else (self.pages if self.pages is not None else 1)
                ),
            )
            # --rps N → at most N remote fetches/second across the walk,
            # including prefetch worker threads
            if self.rps and self.rps > 0:
                fast_validator._min_interval = 1.0 / self.rps
            # Request `items_limit` items per page on remote items
            # endpoints — fewer page fetches under a request quota
            # (None/negative = don't modify URLs, 0 = auto-negotiate)
            fast_validator._items_limit = (
                self.items_limit if self.items_limit is not None else -1
            )
            # Remote sources are STAC APIs or hosted catalogs: API mode
            # additionally follows "data"/"items" links (landing pages link
            # to /collections via rel="data" rather than "child"/"item")
            try:
                if file.startswith("http"):
                    fast_validator.run_api()
                else:
                    fast_validator.run_recursive()
            finally:
                # Clear the stderr progress line even if the walk raised
                if fast_validator._checked_count:
                    sys.stderr.write("\r" + " " * 80 + "\r")
                    sys.stderr.flush()
        self.truncated_lists = list(fast_validator.truncated_endpoints)
        self.fast_total_time = (time.perf_counter() - start_time) * 1000

        results = [
            self._map_fast_recursive_result(result) for result in fast_validator.message
        ]

        # --pydantic: re-validate each object with stac-pydantic models and
        # overwrite the schema-validation fields, matching StacValidate's
        # recursive pydantic mode
        if self.pydantic:
            for raw_result, mapped in zip(fast_validator.message, results):
                obj = fast_validator.loaded_objects.get(raw_result.get("path", ""))
                if not isinstance(obj, dict):
                    continue
                mapped.update(self._pydantic_validate(obj, path=mapped["path"]))

        # Attach the already-loaded documents so display can build lint-only
        # Linters without re-fetching, and run linting and geometry checks
        # per object without re-validating, unless --fast skips them.
        for raw_result, mapped in zip(fast_validator.message, results):
            obj = fast_validator.loaded_objects.get(raw_result.get("path", ""))
            if not isinstance(obj, dict):
                continue
            mapped["original_object"] = obj
            if self.fast:
                continue
            try:
                lint = Linter(
                    obj,
                    config_file=self.config_file,
                    headers=self.headers,
                    geometry=self.geometry,
                    prevalidated=True,
                )
                mapped["best_practices"] = lint.best_practices_msg
                mapped["geometry_errors"] = lint.geometry_errors_msg
            except Exception:
                continue

        # run_recursive() returns early with an empty message list when the
        # root document cannot be loaded; surface that as a failed result
        # instead of an empty summary, carrying the reason it printed
        # before stdout was suppressed.
        if not results and not fast_validator.valid:
            error_message = _first_error_line(captured.getvalue()) or (
                f"Failed to load: {file}"
            )
            results.append(
                {
                    "version": "",
                    "path": file,
                    "schema": [],
                    "asset_type": "",
                    "validation_method": "stac-valid FastValidator",
                    "valid_stac": False,
                    "error_type": "FastValidationError",
                    "error_message": error_message,
                }
            )

        return results

    @staticmethod
    def _map_fast_recursive_result(result: Dict) -> Dict:
        """Map a FastValidator recursive result to the StacValidate message format."""
        stac_type = result.get("stac_type", "")
        stac_version = result.get("stac_version", "")
        schema = (
            [
                f"https://schemas.stacspec.org/v{stac_version}/{stac_type}-spec/json-schema/{stac_type}.json"
            ]
            if stac_type in ("item", "collection", "catalog")
            and stac_version not in ("", "unknown")
            else []
        )
        valid = result.get("valid_stac", False)
        return {
            "version": stac_version,
            "path": result.get("path", ""),
            "id": result.get("id", ""),
            "schema": schema,
            "asset_type": (
                stac_type.upper() if stac_type not in ("", "unknown") else ""
            ),
            "validation_method": "stac-valid FastValidator",
            "valid_stac": valid,
            "error_type": (
                "" if valid else result.get("error_type", "FastValidationError")
            ),
            "error_message": result.get("error_message", ""),
        }

    def set_update_message(self) -> str:
        """Returns a message for users to update their STAC version.

        Returns:
            A string containing a message for users to update their STAC version.
        """
        if not self.version:
            return "Please upgrade to STAC version 1.1.0!"
        elif self.version != "1.1.0":
            return f"Please upgrade from version {self.version} to version 1.1.0!"
        else:
            return "Thanks for using STAC version 1.1.0!"

    def check_links_assets(
        self, num_links: int, url_type: str, format_type: str
    ) -> List[str]:
        """Checks the links and assets in the STAC catalog and returns a list of invalid links of a specified type and format.

        Args:
            num_links (int): The maximum number of invalid links to return.
            url_type (str): The type of URL to check, which can be either 'self' or 'external'.
            format_type (str): The format of the URL to check, which can be either 'html' or 'json'.

        Returns:
            A list of invalid links of the specified type and format. If there are no invalid links, an empty list is returned.
        """
        links = []
        if f"{url_type}_validated" in self.message:
            for invalid_request_url in self.message[f"{url_type}_validated"][
                f"{format_type}_invalid"
            ]:
                if invalid_request_url not in links and "http" in invalid_request_url:
                    links.append(invalid_request_url)
                num_links = num_links - 1
                if num_links == 0:
                    return links
        return links

    def _validate_hrefs(self, url_type: str) -> Dict[str, List[str]]:
        """Validate link or asset hrefs for format and request validity.

        Produces the same ``{url_type}_validated`` message structure that
        StacValidate generated so downstream display is unchanged. Requests
        are streamed (headers only, timeout-bounded) rather than full GETs,
        and relative link hrefs resolve against the document URL.

        Args:
            url_type: Either "links" (checked unconditionally against the
                network) or "assets" (requests skipped when
                ``assets_open_urls`` is False).

        Returns:
            A dict with format_valid/format_invalid/request_valid/
            request_invalid lists of hrefs.
        """
        result: Dict[str, List[str]] = {
            "format_valid": [],
            "format_invalid": [],
            "request_valid": [],
            "request_invalid": [],
        }

        hrefs: List[str] = []
        if url_type == "links":
            entries = self.data.get("links") or []
            doc_url = (
                self.item
                if isinstance(self.item, str) and is_valid_url(self.item)
                else ""
            )
            if not doc_url:
                for link in entries:
                    if not isinstance(link, dict):
                        continue
                    href = link.get("href")
                    if link.get("rel") in ("self", "alternate") and is_url(str(href)):
                        doc_url = href
                        break
            for link in entries:
                href = link.get("href") if isinstance(link, dict) else None
                if not isinstance(href, str) or not href:
                    continue
                if not is_url(href) and doc_url:
                    href = urljoin(doc_url, href)
                hrefs.append(href)
        else:
            entries = self.data.get("assets") or {}
            hrefs = [
                asset["href"]
                for asset in entries.values()
                if isinstance(asset, dict) and isinstance(asset.get("href"), str)
            ]

        open_urls = True if url_type == "links" else self.assets_open_urls
        for href in hrefs:
            if not is_url(href):
                result["format_invalid"].append(href)
                result["request_invalid"].append(href)
                continue
            result["format_valid"].append(href)
            if open_urls:
                try:
                    status = _http_head_status(href, self.headers)
                    bucket = "request_valid" if status == 200 else "request_invalid"
                    result[bucket].append(href)
                except Exception:
                    result["request_invalid"].append(href)

        return result

    def _pydantic_validate(
        self, data: Dict[str, Any], path: str = ""
    ) -> Dict[str, Any]:
        """Validate a STAC document using stac-pydantic models directly.

        Reproduces the message shape StacValidate's pydantic mode produced
        so downstream display is unchanged: ``validation_method`` is
        ``"pydantic"``, ``schema`` names the model used, and failures are
        reported as ``PydanticValidationError``.

        Args:
            data: The STAC document to validate.
            path: Path or URL recorded in the message's ``path`` field.

        Returns:
            A message dict in StacValidate format.
        """
        from .utilities import determine_asset_type

        asset_type = determine_asset_type(data)
        message: Dict[str, Any] = {
            "version": data.get("stac_version", ""),
            "path": path,
            "schema": [""],
            "valid_stac": False,
            "asset_type": asset_type,
            "validation_method": "pydantic",
            "error_type": "",
            "error_message": "",
        }
        try:
            from pydantic import ValidationError
            from stac_pydantic import Catalog, Collection, Item, ItemCollection
            from stac_pydantic.extensions import validate_extensions

            models: Dict[str, Any] = {
                "ITEM": Item,
                "COLLECTION": Collection,
                "CATALOG": Catalog,
                "FEATURECOLLECTION": ItemCollection,
            }
            model = models.get(asset_type)
            if model is None:
                raise ValueError(
                    f"Unsupported STAC type for Pydantic validation: {asset_type}"
                )
            validated = model.model_validate(data)
            message["schema"] = [f"stac-pydantic {model.__name__} model"]

            if data.get("stac_extensions"):
                if asset_type in ("ITEM", "COLLECTION"):
                    validate_extensions(validated, reraise_exception=True)
                message["extension_schemas"] = list(data["stac_extensions"])

            message["valid_stac"] = True
            message["model_validation"] = "passed"
        except ValidationError as e:
            error_details = [
                f"{' -> '.join(map(str, err.get('loc', [])))}: {err.get('msg', '')}"
                for err in e.errors()
            ]
            message["error_type"] = "PydanticValidationError"
            message["error_message"] = (
                f"Pydantic validation failed for {asset_type}: "
                f"{'; '.join(error_details)}"
            )
        except Exception as e:
            message["error_type"] = "PydanticValidationError"
            message["error_message"] = str(e)
        return message

    def get_message_field(self, field_name: str) -> str:
        """Get a field from the validation message.

        Args:
            field_name: The name of the field to retrieve (e.g., 'error_type', 'error_message')

        Returns:
            The value of the field if it exists, otherwise an empty string.
        """
        return self.message.get(field_name, "")

    def check_summaries(self) -> bool:
        """Check if a Collection asset has a "summaries" property.

        Returns:
            A boolean indicating whether the Collection asset has a "summaries" property.
        """
        if self.asset_type == "COLLECTION":
            return "summaries" in self.data
        else:
            return False

    def check_bloated_links(self, max_links: Optional[int] = 20) -> bool:
        """Checks if the number of links in the STAC data exceeds a certain maximum.

        Args:
            max_links (Optional[int]): The maximum number of links that the STAC data is allowed to have. Default is 20.

        Returns:
            bool: A boolean indicating if the number of links in the STAC data exceeds the specified maximum.
        """
        if "links" in self.data:
            return len(self.data["links"]) > max_links
        else:
            return False

    def check_bloated_metadata(self, max_properties: Optional[int] = 20) -> bool:
        """Checks whether a STAC item's metadata contains too many properties.

        Args:
            max_properties (int, optional): The maximum number of properties that the metadata can contain before it is
                considered too bloated. Defaults to 20.

        Returns:
            bool: True if the number of properties in the metadata exceeds the maximum number of properties specified by
                `max_properties`, False otherwise.
        """
        if "properties" in self.data:
            return len(self.data["properties"].keys()) > max_properties
        return False

    def check_datetime_null(self) -> bool:
        """Checks if the STAC item has a null datetime property.

        Returns:
            bool: A boolean indicating whether the datetime property is null (True) or not (False).
        """
        if "properties" in self.data:
            if "datetime" in self.data["properties"]:
                if self.data["properties"]["datetime"] is None:
                    return True
        else:
            return False
        return False

    def check_unlocated(self) -> bool:
        """Checks if a STAC item is unlocated, i.e., has no geometry but has a bounding box.

        Returns:
            bool: True if the STAC item is unlocated, False otherwise.
        """
        if "geometry" in self.data:
            return (
                self.data.get("geometry") is None and self.data.get("bbox") is not None
            )
        else:
            return False

    def check_geometry_null(self) -> bool:
        """Checks if a STAC item has a null geometry property.

        Returns:
            bool: A boolean indicating whether the geometry property is null (True) or not (False).
        """
        if "geometry" in self.data:
            return self.data.get("geometry") is None
        else:
            return False

    def check_bbox_matches_geometry(
        self,
    ) -> Union[bool, Tuple[bool, List[float], List[float], List[float]]]:
        """Checks if the bbox of a STAC item matches its geometry.

        This function verifies that the bounding box (bbox) accurately represents
        the minimum bounding rectangle of the item's geometry. It only applies to
        items with non-null geometry of type Polygon or MultiPolygon.

        Returns:
            Union[bool, Tuple[bool, List[float], List[float], List[float]]]:
                - True if the bbox matches the geometry or if the check is not applicable
                  (e.g., null geometry or non-polygon type).
                - When there's a mismatch: a tuple containing (False, calculated_bbox, actual_bbox, differences)
        """
        # Skip check if geometry is null or bbox is not present
        if (
            "geometry" not in self.data
            or self.data.get("geometry") is None
            or "bbox" not in self.data
            or self.data.get("bbox") is None
        ):
            return True

        geometry = self.data.get("geometry")
        bbox = self.data.get("bbox")

        # Only process Polygon and MultiPolygon geometries
        geom_type = geometry.get("type")
        if geom_type not in ["Polygon", "MultiPolygon"]:
            return True

        # Extract coordinates based on geometry type
        coordinates = []
        if geom_type == "Polygon":
            # For Polygon, use the exterior ring (first element)
            if len(geometry.get("coordinates", [])) > 0:
                coordinates = geometry.get("coordinates")[0]
        elif geom_type == "MultiPolygon":
            # For MultiPolygon, collect all coordinates from all polygons
            for polygon in geometry.get("coordinates", []):
                if len(polygon) > 0:
                    coordinates.extend(polygon[0])

        # If no valid coordinates, skip check
        if not coordinates:
            return True

        # Calculate min/max from coordinates
        lons = [coord[0] for coord in coordinates]
        lats = [coord[1] for coord in coordinates]

        calc_bbox = [min(lons), min(lats), max(lons), max(lats)]

        # Allow for differences that would be invisible when rounded to 6 decimal places
        # 1e-6 would be exactly at the 6th decimal place, so use 5e-7 to be just under that threshold
        epsilon = 5e-7
        differences = [abs(bbox[i] - calc_bbox[i]) for i in range(4)]

        if any(diff > epsilon for diff in differences):
            # Return False along with the calculated bbox, actual bbox, and the differences
            return (False, calc_bbox, bbox, differences)

        return True

    def check_searchable_identifiers(self) -> bool:
        """Checks if the identifiers of a STAC item are searchable, i.e.,
        they only contain lowercase letters, numbers, hyphens, and underscores.

        Returns:
            bool: True if the identifiers are searchable, False otherwise.
        """
        if self.asset_type == "ITEM":
            for letter in self.object_id:
                if (
                    letter.islower()
                    or letter.isnumeric()
                    or letter == "-"
                    or letter == "_"
                ):
                    pass
                else:
                    return False
        return True

    def check_percent_encoded(self) -> bool:
        """Checks if the identifiers of a STAC item are percent-encoded, i.e.,
        they only contain lowercase letters, numbers, hyphens, and underscores.

        Returns:
            bool: True if the identifiers are percent-encoded, False otherwise.
        """
        return self.asset_type == "ITEM" and (
            "/" in self.object_id or ":" in self.object_id
        )

    def check_thumbnail(self) -> bool:
        """Checks if the thumbnail of a STAC item is valid, i.e., it has a valid format.

        Returns:
            bool: True if the thumbnail is valid, False otherwise.
        """
        if "assets" in self.data:
            if "thumbnail" in self.data["assets"]:
                if "type" in self.data["assets"]["thumbnail"]:
                    if (
                        "png" in self.data["assets"]["thumbnail"]["type"]
                        or "jpeg" in self.data["assets"]["thumbnail"]["type"]
                        or "jpg" in self.data["assets"]["thumbnail"]["type"]
                        or "webp" in self.data["assets"]["thumbnail"]["type"]
                    ):
                        return True
                    else:
                        return False
        return True

    def check_links_title_field(self) -> bool:
        """Checks if all links in a STAC collection or catalog have a 'title' field.
        The 'title' field is not required for the 'self' link.

        Returns:
            bool: True if all links have a 'title' field, False otherwise.
        """
        if self.asset_type == "COLLECTION" or self.asset_type == "CATALOG":
            for link in self.data["links"]:
                if "title" not in link and link["rel"] != "self":
                    return False
        return True

    def check_links_self(self) -> bool:
        """Checks whether the "self" link is present in the STAC collection or catalog or absent in STAC item.

        Returns:
            bool: True if the "self" link is present in STAC collection or catalog or absent in STAC item, False otherwise.
        """
        if self.asset_type == "ITEM":
            return True
        if self.asset_type == "COLLECTION" or self.asset_type == "CATALOG":
            for link in self.data["links"]:
                if "self" in link["rel"]:
                    return True
        return False

    def check_item_id_file_name(self) -> bool:
        if self.asset_type == "ITEM" and self.object_id != self.file_name:
            return False
        else:
            return True

    def check_catalog_file_name(self) -> bool:
        """Checks whether the filename of a Catalog or Collection conforms to the STAC specification.

        Returns:
            bool: True if the filename is valid, False otherwise.
        """
        if isinstance(self.item, str) and ".json" in self.item:
            if self.asset_type == "CATALOG" and "catalog.json" not in self.item:
                return False
            elif self.asset_type == "COLLECTION" and "collection.json" not in self.item:
                return False
            return True
        else:
            return True

    def check_geometry_coordinates_definite_errors(
        self,
    ) -> Union[bool, Tuple[bool, List]]:
        """Checks if the coordinates in a geometry contain definite errors.

        This function checks for coordinates that definitely violate the GeoJSON specification:

        1. Latitude values (second element) exceed ±90 degrees
        2. Longitude values (first element) exceed ±180 degrees

        This check focuses on definite errors rather than potential/likely errors.
        For checking potential errors (likely reversed coordinates), use check_geometry_coordinates_order().

        Returns:
            Union[bool, Tuple[bool, List]]:
                - If no errors: True
                - If errors found: (False, list_of_invalid_coordinates)
        """
        if "geometry" not in self.data or self.data.get("geometry") is None:
            return True

        geometry = self.data.get("geometry")
        invalid_coords = []

        # Function to check a single coordinate pair for definite errors
        def is_within_valid_ranges(coord):
            if len(coord) < 2:
                return True  # Not enough elements to check

            lon, lat = coord[0], coord[1]

            # Check if latitude (second value) is outside the valid range
            if abs(lat) > 90:
                invalid_coords.append((lon, lat, "latitude > ±90°"))
                return False

            # Check if longitude (first value) is outside the valid range
            if abs(lon) > 180:
                invalid_coords.append((lon, lat, "longitude > ±180°"))
                return False

            return True

        # Function to recursively check all coordinates in a geometry
        def check_coordinates(coords):
            if isinstance(coords, list):
                if coords and isinstance(coords[0], (int, float)):
                    # This is a single coordinate
                    return is_within_valid_ranges(coords)
                else:
                    # This is a list of coordinates or a list of lists of coordinates
                    return all(check_coordinates(coord) for coord in coords)
            return True

        result = check_coordinates(geometry.get("coordinates", []))

        if result:
            return True
        else:
            return (False, invalid_coords)

    def check_geometry_coordinates_order(self) -> bool:
        """Checks if the coordinates in a geometry may be in the incorrect order.

        This function uses a heuristic to detect coordinates that are likely in the wrong order
        (latitude, longitude instead of longitude, latitude). It looks for cases where:
        - The first value (supposed to be longitude) is > 90 degrees
        - The second value (supposed to be latitude) is < 90 degrees
        - The first value is more than twice the second value

        For checking definite errors (values outside valid ranges), use check_geometry_coordinates_definite_errors().

        Returns:
            bool: True if coordinates appear to be in the correct order, False if they may be reversed.
        """
        if "geometry" not in self.data or self.data.get("geometry") is None:
            return True

        geometry = self.data.get("geometry")

        # Function to check if a single coordinate pair is likely in the correct order
        def is_likely_correct_order(coord):
            if len(coord) < 2:
                return True  # Not enough elements to check

            lon, lat = coord[0], coord[1]

            # Heuristic: If the supposed longitude is > 90 and the supposed latitude is < 90,
            # and the longitude is more than twice the latitude, it's likely in the correct order
            if abs(lon) > 90 and abs(lat) < 90 and abs(lon) > abs(lat) * 2:
                return False

            return True

        # Function to recursively check all coordinates in a geometry
        def check_coordinates(coords):
            if isinstance(coords, list):
                if coords and isinstance(coords[0], (int, float)):
                    # This is a single coordinate
                    return is_likely_correct_order(coords)
                else:
                    # This is a list of coordinates or a list of lists of coordinates
                    return all(check_coordinates(coord) for coord in coords)
            return True

        return check_coordinates(geometry.get("coordinates", []))

    def check_bbox_antimeridian(self) -> bool:
        """
        Checks if a bbox that crosses the antimeridian is correctly formatted.

        According to the GeoJSON spec, when a bbox crosses the antimeridian (180°/-180° longitude),
        the minimum longitude (bbox[0]) should be greater than the maximum longitude (bbox[2]).
        This method checks if this convention is followed correctly.

        Returns:
            bool: True if the bbox is valid (either doesn't cross antimeridian or crosses it correctly),
                  False if it incorrectly crosses the antimeridian.
        """
        if "bbox" not in self.data:
            return True

        bbox = self.data.get("bbox")
        if not isinstance(bbox, (list, tuple)):
            return True

        # Extract the 2D part of the bbox (ignoring elevation if present)
        if len(bbox) == 4:  # 2D bbox [west, south, east, north]
            west, _, east, _ = bbox
        elif len(bbox) == 6:  # 3D bbox [west, south, min_elev, east, north, max_elev]
            west, _, _, east, _, _ = bbox
        else:
            return True

        # Check if the bbox appears to cross the antimeridian
        # This is the case when west > east in a valid bbox that crosses the antimeridian
        # For example: [170, -10, -170, 10] crosses the antimeridian correctly
        # But [-170, -10, 170, 10] is incorrectly belting the globe

        # Invalid if bbox "belts the globe" (too wide)
        if west < east and (east - west) > 180:
            return False
        # Otherwise, valid (normal or valid antimeridian crossing)
        return True

    def create_best_practices_dict(self) -> Dict:
        """Creates a dictionary of best practices violations for the current STAC object. The violations are determined
        by a set of configurable linting rules specified in the config file.

        Returns:
            A dictionary of best practices violations for the current STAC object. The keys in the dictionary correspond
            to the linting rules that were violated, and the values are lists of strings containing error messages and
            recommendations for how to fix the violations.
        """
        best_practices_dict = {}
        linting_config = self.config["linting"]
        geometry_validation_config = self.config["geometry_validation"]
        max_links = self.config["settings"]["max_links"]
        max_properties = self.config["settings"]["max_properties"]

        # best practices - item ids should only contain searchable identifiers
        if (
            self.check_searchable_identifiers() == False
            and linting_config["searchable_identifiers"] == True
        ):
            msg_1 = f"Item name '{self.object_id}' should only contain Searchable identifiers"
            msg_2 = "Identifiers should consist of only lowercase characters, numbers, '_', and '-'"
            best_practices_dict["searchable_identifiers"] = [msg_1, msg_2]

        # best practices - item ids should not contain ':' or '/' characters
        if self.check_percent_encoded() and linting_config["percent_encoded"] == True:
            msg_1 = f"Item name '{self.object_id}' should not contain ':' or '/'"
            msg_2 = "https://github.com/radiantearth/stac-spec/blob/master/best-practices.md#item-ids"
            best_practices_dict["percent_encoded"] = [msg_1, msg_2]

        # best practices - item ids should match file names
        if (
            not self.check_item_id_file_name()
            and linting_config["item_id_file_name"] == True
        ):
            msg_1 = f"Item file names should match their ids: '{self.file_name}' not equal to '{self.object_id}"
            best_practices_dict["check_item_id"] = [msg_1]

        # best practices - collection and catalog file names should be collection.json and catalog.json
        if (
            self.check_catalog_file_name() == False
            and linting_config["catalog_id_file_name"] == True
        ):
            msg_1 = f"Object should be called '{self.asset_type.lower()}.json' not '{self.file_name}.json'"
            best_practices_dict["check_catalog_id"] = [msg_1]

        # best practices - collections should contain summaries
        if (
            self.asset_type == "COLLECTION"
            and self.check_summaries() == False
            and linting_config["check_summaries"] == True
        ):
            msg_1 = "A STAC collection should contain a summaries field"
            msg_2 = "It is recommended to store information like eo:bands in summaries"
            best_practices_dict["check_summaries"] = [msg_1, msg_2]

        # best practices - datetime fields should not be set to null
        if self.check_datetime_null() and linting_config["null_datetime"] == True:
            msg_1 = "Please avoid setting the datetime field to null, many clients search on this field"
            best_practices_dict["datetime_null"] = [msg_1]

        # best practices - check unlocated items to make sure bbox field is not set
        if self.check_unlocated() and linting_config["check_unlocated"] == True:
            msg_1 = "Unlocated item. Please avoid setting the bbox field when geometry is set to null"
            best_practices_dict["check_unlocated"] = [msg_1]

        # best practices - recommend items have a geometry
        if self.check_geometry_null() and linting_config["check_geometry"] == True:
            msg_1 = "All items should have a geometry field. STAC is not meant for non-spatial data"
            best_practices_dict["null_geometry"] = [msg_1]

        # Geometry coordinate checks are opt-in (geometry_validation.enabled
        # or the --geometry flag); skip evaluating them entirely when off
        gv_enabled = geometry_validation_config.get("enabled", True)

        # best practices - check if bbox matches geometry
        bbox_check_result = self.check_bbox_matches_geometry() if gv_enabled else True
        bbox_mismatch = False

        if isinstance(bbox_check_result, tuple):
            bbox_mismatch = not bbox_check_result[0]
        else:
            bbox_mismatch = not bbox_check_result

        if (
            bbox_mismatch
            and geometry_validation_config.get("check_bbox_geometry_match", True)
            == True
        ):
            if isinstance(bbox_check_result, tuple):
                # Unpack the result
                _, calc_bbox, actual_bbox, differences = bbox_check_result

                # Format the bbox values for display
                calc_bbox_str = ", ".join([f"{v:.6f}" for v in calc_bbox])
                actual_bbox_str = ", ".join([f"{v:.6f}" for v in actual_bbox])

                # Create a more detailed message about which coordinates differ
                coordinate_labels = [
                    "min longitude",
                    "min latitude",
                    "max longitude",
                    "max latitude",
                ]
                mismatch_details = []

                # Use the same epsilon threshold as in check_bbox_matches_geometry
                epsilon = 5e-7

                for i, (diff, label) in enumerate(zip(differences, coordinate_labels)):
                    if diff > epsilon:
                        mismatch_details.append(
                            f"{label}: calculated={calc_bbox[i]:.6f}, actual={actual_bbox[i]:.6f}, diff={diff:.7f}"
                        )

                msg_1 = "The bbox field does not match the bounds of the geometry. The bbox should be the minimum bounding rectangle of the geometry."
                msg_2 = f"Calculated bbox from geometry: [{calc_bbox_str}]"
                msg_3 = f"Actual bbox in metadata: [{actual_bbox_str}]"

                messages = [msg_1, msg_2, msg_3]
                if mismatch_details:
                    messages.append("Mismatched coordinates:")
                    messages.extend(mismatch_details)
                else:
                    # If we got here but there are no visible differences at 6 decimal places,
                    # add a note explaining that the differences are too small to matter
                    messages.append(
                        "Note: The differences are too small to be visible at 6 decimal places and can be ignored."
                    )

                best_practices_dict["bbox_geometry_mismatch"] = messages
            else:
                msg_1 = "The bbox field does not match the bounds of the geometry. The bbox should be the minimum bounding rectangle of the geometry."
                best_practices_dict["bbox_geometry_mismatch"] = [msg_1]

        # check to see if there are too many links
        if (
            self.check_bloated_links(max_links=max_links)
            and linting_config["bloated_links"] == True
        ):
            msg_1 = f"You have {len(self.data['links'])} links. Please consider using sub-collections or sub-catalogs"
            best_practices_dict["bloated_links"] = [msg_1]

        # best practices - check for bloated metadata in properties
        if (
            self.check_bloated_metadata(max_properties=max_properties)
            and linting_config["bloated_metadata"] == True
        ):
            msg_1 = f"You have {len(self.data['properties'])} properties. Please consider using links to avoid bloated metadata"
            best_practices_dict["bloated_metadata"] = [msg_1]

        # best practices - ensure thumbnail is a small file size ["png", "jpeg", "jpg", "webp"]
        if (
            not self.check_thumbnail()
            and self.asset_type == "ITEM"
            and linting_config["check_thumbnail"] == True
        ):
            msg_1 = "A thumbnail should have a small file size ie. png, jpeg, jpg, webp"
            best_practices_dict["check_thumbnail"] = [msg_1]

        # best practices - ensure that links in catalogs and collections include a title field
        if not self.check_links_title_field() and linting_config["links_title"] == True:
            msg_1 = (
                "Links in catalogs and collections should always have a 'title' field"
            )
            best_practices_dict["check_links_title"] = [msg_1]

        # best practices - ensure that links in catalogs and collections include self link
        if not self.check_links_self() and linting_config["links_self"] == True:
            msg_1 = "A link to 'self' in links is strongly recommended"
            best_practices_dict["check_links_self"] = [msg_1]

        # best practices - ensure that geometry coordinates are in the correct order
        if (
            gv_enabled
            and not self.check_geometry_coordinates_order()
            and geometry_validation_config.get("geometry_coordinates_order", True)
            == True
        ):
            msg_1 = "Geometry coordinates may be in the wrong order (required order: longitude, latitude)"
            best_practices_dict["geometry_coordinates_order"] = [msg_1]

        # best practices - check if geometry coordinates contain definite errors
        definite_errors_result = (
            self.check_geometry_coordinates_definite_errors() if gv_enabled else True
        )

        # Check if we have a separate config entry for definite errors, otherwise use the same as order check
        config_key = "geometry_coordinates_definite_errors"
        if config_key not in geometry_validation_config:
            config_key = "geometry_coordinates_order"

        if (
            isinstance(definite_errors_result, tuple)
            and not definite_errors_result[0]
            and geometry_validation_config.get(config_key, True)
        ):
            # We have definite errors with invalid coordinates
            _, invalid_coords = definite_errors_result

            # Base message
            msg_1 = "Geometry coordinates contain invalid values that violate the GeoJSON specification (latitude must be between -90 and 90, longitude between -180 and 180)"

            # Add details about invalid coordinates (limit to first 5 to avoid excessive output)
            messages = [msg_1]
            for i, (lon, lat, reason) in enumerate(invalid_coords[:5]):
                messages.append(f"Invalid coordinate: [{lon}, {lat}] - {reason}")

            if len(invalid_coords) > 5:
                messages.append(
                    f"...and {len(invalid_coords) - 5} more invalid coordinates"
                )

            best_practices_dict["geometry_coordinates_definite_errors"] = messages
        elif definite_errors_result is False and geometry_validation_config.get(
            config_key, True
        ):
            # Simple case (backward compatibility)
            msg_1 = "Geometry coordinates contain invalid values that violate the GeoJSON specification (latitude must be between -90 and 90, longitude between -180 and 180)"
            best_practices_dict["geometry_coordinates_definite_errors"] = [msg_1]

        # Check if a bbox that crosses the antimeridian is correctly formatted
        if (
            gv_enabled
            and not self.check_bbox_antimeridian()
            and geometry_validation_config.get("check_bbox_antimeridian", True)
        ):
            # Get the bbox values to include in the error message
            bbox = self.data.get("bbox", [])

            if len(bbox) == 4:  # 2D bbox [west, south, east, north]
                west, _, east, _ = bbox
            elif (
                len(bbox) == 6
            ):  # 3D bbox [west, south, min_elev, east, north, max_elev]
                west, _, _, east, _, _ = bbox

            msg_1 = f"BBox crossing the antimeridian should have west longitude > east longitude (found west={west}, east={east})"
            msg_2 = f"Current bbox format appears to be belting the globe instead of properly crossing the antimeridian. Bbox: {bbox}"

            best_practices_dict["check_bbox_antimeridian"] = [msg_1, msg_2]

        return best_practices_dict

    def create_best_practices_msg(self) -> List[str]:
        """
        Generates a list of best practices messages based on the results of the 'create_best_practices_dict' method.

        Returns:
            A list of strings, where each string contains a best practice message. Each message starts with the
            'STAC Best Practices:' base string and is followed by a specific recommendation. Each message is indented
            with four spaces, and there is an empty string between each message for readability.
        """
        best_practices = list()
        base_string = "STAC Best Practices: "
        best_practices.append(base_string)

        # --fast skips best practices checks
        if self.fast:
            return best_practices

        best_practices_dict = self.create_best_practices_dict()

        # Filter out geometry-related errors as they will be displayed separately
        geometry_keys = [
            "geometry_coordinates_order",
            "geometry_coordinates_definite_errors",
            "check_bbox_antimeridian",
            "check_bbox_geometry_match",
            "bbox_geometry_mismatch",
        ]
        filtered_dict = {
            k: v for k, v in best_practices_dict.items() if k not in geometry_keys
        }

        for _, v in filtered_dict.items():
            for value in v:
                best_practices.extend([value])
            best_practices.extend([""])

        return best_practices

    def create_geometry_errors_msg(self) -> List[str]:
        """
        Generates a list of geometry-related error messages based on the results of the 'create_best_practices_dict' method.

        This separates geometry coordinate validation errors from other best practices for clearer presentation.

        Returns:
            A list of strings, where each string contains a geometry error message. Each message starts with the
            'Geometry Validation Errors [BETA]:' base string and is followed by specific details. Each message is indented
            with four spaces, and there is an empty string between each message for readability.
        """
        # --fast skips geometry validation
        if self.fast:
            return []

        # Check if geometry validation is enabled
        geometry_config = self.config.get("geometry_validation", {})
        if not geometry_config.get("enabled", True):
            return []  # Geometry validation is disabled

        geometry_errors = list()
        base_string = "Geometry Validation [BETA]: "
        geometry_errors.append(base_string)

        best_practices_dict = self.create_best_practices_dict()

        # Extract only geometry-related errors
        geometry_keys = [
            "geometry_coordinates_order",
            "geometry_coordinates_definite_errors",
            "check_bbox_antimeridian",
            "check_bbox_geometry_match",
            "bbox_geometry_mismatch",
        ]
        geometry_dict = {
            k: v for k, v in best_practices_dict.items() if k in geometry_keys
        }

        if not geometry_dict:
            return []  # No geometry errors found

        for _, v in geometry_dict.items():
            for value in v:
                geometry_errors.extend([value])
            geometry_errors.extend([""])

        return geometry_errors
