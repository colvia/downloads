"""Offline checks for a later release. No network, signer or publication entry point.

The caller supplies a trusted root, the verified predecessor and the approved
file identities. A successful comparison never authorizes a Pages change.
"""
import re
import zipfile

import publish as pub
from publish import require

MAX_RELEASE_BYTES = 2**31 - 1
MAX_REDIRECTS = 3
_POLICY = "colvia_delivery"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SEGMENT = re.compile(r"[A-Za-z0-9_~.+-]+")
_QUERY = re.compile(r"(?:[A-Za-z0-9_.~!$&'()*+,;=:/?-]|%[A-Fa-f0-9]{2})+")
_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")


def _version(value):
    require(isinstance(value, str) and _VERSION.fullmatch(value), "noncanonical release")
    return tuple(map(int, value.split(".")))


def _origin(value):
    require(isinstance(value, str) and value.startswith("https://"), "expected an HTTPS origin")
    host = value[8:]
    labels = host.split(".")
    require(len(host) <= 253 and len(labels) >= 2 and all(_LABEL.fullmatch(label) for label in labels)
            and re.fullmatch("[a-z]{2,63}", labels[-1])
            and labels[-1] not in ("local", "localhost", "internal", "lan", "home", "arpa"),
            "expected a canonical public DNS name")


def check_route(policy, redirects=()):
    """Check signed origins and the sequence of observed absolute redirects."""
    require(isinstance(policy, dict) and set(policy) == {"version", "url", "origins"}
            and type(policy["version"]) is int and policy["version"] == 1, "unknown delivery policy")
    origins = policy["origins"]
    require(isinstance(origins, list) and 1 <= len(origins) <= 8, "invalid origin count")
    for value in origins:
        _origin(value)
    require(len(set(origins)) == len(origins), "duplicate delivery origin")
    require(isinstance(redirects, (list, tuple)) and len(redirects) <= MAX_REDIRECTS, "redirect limit")
    initial = previous = None
    for index, url in enumerate((policy["url"], *redirects)):
        require(isinstance(url, str) and len(url) <= (16384 if index else 2048), "invalid delivery URL")
        base, separator, query = url.partition("?")
        host, slash, path = base[8:].partition("/")
        origin = base[:8] + host
        require(origin in origins and slash and
                all(part not in (".", "..") and _SEGMENT.fullmatch(part) for part in path.split("/")),
                "invalid ZIP origin or path")
        if not index:
            require(not separator and path.endswith(".zip") and path.split("/")[-1] != ".zip",
                    "expected a durable ZIP URL")
            initial = origin
        if separator:
            require(origin not in (previous, initial) and index == len(redirects) and _QUERY.fullmatch(query),
                    "query permitted only on the final redirected download")
        previous = origin


def _identity(row):
    return {k: row[k] for k in ("length", "hashes", "custom")}


def _checked_targets(platform, rows, release):
    """Authenticate the relationship among the bridge, latest ZIP and aliases."""
    name = f"colvia-{platform}.zip"
    latest = "release-" + name
    require(isinstance(rows, dict) and name in rows and latest in rows, "missing delivery name")
    old = pub.validate_target(platform, rows[name], pub.BRIDGE)
    external = release != pub.BRIDGE
    current = pub.validate_target(platform, rows[latest], release, external=external)
    if external:
        require(_version(release) > _version(pub.BRIDGE)
                and current["sequence"] > old["sequence"] and rows[name]["hashes"] != rows[latest]["hashes"]
                and current["manifest_sha256"] != old["manifest_sha256"], "bridge was not advanced")
        check_route(rows[latest][_POLICY])
    else:
        require(rows[name] == rows[latest], "bridge mismatch")
    aliases = {k: v for k, v in rows.items() if k not in (name, latest)}
    if platform.startswith("windows-"):
        require(aliases.get("winget-0.7.1-" + name)
                and aliases.get(f"winget-{pub.BRIDGE}-{name}") == rows[name]
                and aliases.get(f"winget-{release}-{name}") == rows[latest], "invalid WinGet names")
        for key, row in aliases.items():
            version = key.removeprefix("winget-").removesuffix("-" + name)
            require(key == f"winget-{version}-{name}" and _version("0.7.1") <= _version(version) <= _version(release),
                    "invalid WinGet version")
            remote = _version(version) > _version(pub.BRIDGE)
            pub.validate_target(platform, row, version, external=remote)
            if remote:
                check_route(row[_POLICY])
    else:
        require(not aliases, "unexpected macOS alias")
    return current, aliases


def _matches_receipt(row, receipt):
    expected = {"pin": {"bytes": row["length"], "sha256": row["hashes"]["sha256"]},
                "policy_sha256": pub.sha(pub.encode(row[_POLICY]))}
    return isinstance(receipt, dict) and pub.encode(receipt) == pub.encode(expected)


def verify_next(platform, trusted_root, previous, incoming, expected, *, at, history_receipts=None):
    """Check a signed targets change against the *selected* predecessor.

    This runs before split delivery. Verify timestamp and snapshot selection
    separately. The caller must never select an earlier role from a version
    number alone. An expired predecessor remains evidence for comparison.
    Supply route_receipt results keyed by the exact historical WinGet names
    whose signed URL or origin policy changed. The latest alias shares the
    current ZIP check in check_delivery.
    """
    from tuf.api.exceptions import RepositoryError

    require(platform in pub.PLATFORMS and _version(expected) > _version(pub.BRIDGE), "invalid release scope")
    require(trusted_root.consistent_snapshot and trusted_root.expires > at, "invalid delivery trust root")
    roles = []
    for raw in (previous, incoming):
        require(isinstance(raw, bytes) and 0 < len(raw) <= pub.JSON_LIMIT, "invalid targets size")
        try:
            doc = pub.metadata(raw, "targets")
            trusted_root.verify_delegate("targets", doc.signed_bytes, doc.signatures)
        except (RepositoryError, TypeError, ValueError, KeyError) as e:
            raise pub.Stop("untrusted targets role") from e
        require(doc.signed.delegations is None, "unexpected delegated targets")
        roles.append(doc.signed)
    before, after = roles
    require(after.version > before.version and after.expires > at, "old or expired targets role")
    old, new = (role.to_dict()["targets"] for role in roles)
    ordinary = f"colvia-{platform}.zip"
    latest = "release-" + ordinary
    try:
        prior = old[latest]["custom"]["colvia"]["release"]
    except (KeyError, TypeError) as e:
        raise pub.Stop("missing previous latest target") from e
    prior_desc, prior_aliases = _checked_targets(platform, old, prior)
    next_desc, aliases = _checked_targets(platform, new, expected)
    require(new[ordinary] == old[ordinary], "changed pinned bridge")
    allowed = set(prior_aliases)
    if platform.startswith("windows-"):
        allowed.add(f"winget-{expected}-{ordinary}")
    require(aliases.keys() == allowed and all(_identity(aliases[k]) == _identity(row)
                                              for k, row in prior_aliases.items()), "rewritten WinGet history")
    if prior == expected:
        require(_identity(new[latest]) == _identity(old[latest]), "replaced existing release")
    else:
        require(_version(expected) > _version(prior) and next_desc["sequence"] > prior_desc["sequence"]
                and prior_desc["manifest_sha256"] != next_desc["manifest_sha256"]
                and old[latest]["hashes"] != new[latest]["hashes"], "release sequence did not advance")
    latest_alias = f"winget-{expected}-{ordinary}"
    changed = {key for key, row in prior_aliases.items()
               if key != latest_alias and row.get(_POLICY) != aliases[key].get(_POLICY)}
    history = {} if history_receipts is None else history_receipts
    require(isinstance(history, dict) and history.keys() == changed, "wrong historical WinGet route inventory")
    for key in changed:
        require(_matches_receipt(aliases[key], history[key]), "stale historical WinGet route")
    return new[latest]


def missing_assets(release, approved, observed):
    """Plan a retry from exact per-asset pins, with no combined ZIP size cap."""
    require(_version(release) >= _version(pub.BRIDGE), "invalid transfer version")
    packages = {f"colvia-v{release}-{p}.zip" for p in pub.PLATFORMS}
    setups = {f"colvia-{release}-{p}-setup.exe" for p in pub.PLATFORMS if p.startswith("windows-")}
    names = packages | setups | {pub.MAC_ASSET, "SHA256SUMS.txt"}
    require(isinstance(approved, dict) and approved.keys() == names and
            isinstance(observed, dict) and observed.keys() <= names, "incorrect transfer inventory")
    for name, pin in approved.items():
        limit = pub.JSON_LIMIT if name in (pub.MAC_ASSET, "SHA256SUMS.txt") else MAX_RELEASE_BYTES
        if name in packages and release == pub.BRIDGE:
            limit = 512 * 1024**2
        require(isinstance(pin, dict) and set(pin) == {"bytes", "sha256"}
                and pub.is_sha(pin["sha256"]) and type(pin["bytes"]) is int and 0 < pin["bytes"] <= limit,
                "invalid asset identity or size")
        if name in observed:
            require(pub.encode(pin) == pub.encode(observed[name]), "conflicting published asset")
    checksums = "".join(f"{approved[n]['sha256']}  {n}\n" for n in sorted(names - {"SHA256SUMS.txt"})).encode()
    require(approved["SHA256SUMS.txt"] == {"bytes": len(checksums), "sha256": pub.sha(checksums)},
            "unbound release checksums")
    return sorted(names - observed.keys())


# Local rehearsal only. The live two-file staging contract is unchanged.
BRIDGE_CONTROL = "publish-control.zip"


def _control_pins(plan):
    require(plan.tag == pub.BRIDGE_TAG, "split staging requires the bridge")
    assets = plan.release_pins
    missing_assets(pub.BRIDGE, assets, {})
    names = {plan.release_path(name) for name in assets}
    require(len(names) == len(assets), "conflicting split staging paths")
    return {path: row for path, row in plan.archive_pins.items() if path not in names}


def _copy_asset(source, destination, expected):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as stream, destination.open("xb") as out:
        require(pub.pin(stream, expected["bytes"], out) == expected, "split asset differs from manifest")


def pack_bridge(spec_path, source, output):
    """Make a control ZIP and seven separate files from a local bridge tree."""
    plan, files, notes = pub.input_plan(spec_path, source, output)
    control = _control_pins(plan)
    output.mkdir()
    with zipfile.ZipFile(output / BRIDGE_CONTROL, "x", compression=zipfile.ZIP_STORED) as archive:
        for path in sorted(control):
            archive.write(notes if path == "RELEASE-NOTES.md" else files[path], path)
    require((output / BRIDGE_CONTROL).stat().st_size <= pub.STAGING_ZIP_LIMIT,
            "split control archive exceeds size limit")
    for name, expected in plan.release_pins.items():
        if name == "SHA256SUMS.txt":
            with (output / name).open("xb") as out:
                out.write(plan.checksum_bytes())
        else:
            _copy_asset(files[plan.release_path(name)], output / name, expected)
    with (output / pub.MANIFEST).open("xb") as out:
        out.write(plan.raw)
    return plan


def verify_bridge(stage, digest, work):
    """Reassemble a private staging directory and verify it before any live checks."""
    require(stage.is_dir() and not stage.is_symlink(), "expected split staging directory")
    files = list(stage.iterdir())
    names = {path.name for path in files}
    require(pub.MANIFEST in names and all(not p.is_symlink() and p.is_file() for p in files),
            "invalid split staging member")
    plan = pub.read_plan(pub.bounded_bytes(stage / pub.MANIFEST), pub.BRIDGE_TAG, digest)
    require(names == {pub.MANIFEST, BRIDGE_CONTROL, *plan.release_pins}, "wrong split staging inventory")
    control = _control_pins(plan)
    work.mkdir()
    payload = pub.extract_members(stage / BRIDGE_CONTROL, control, work)
    for name, expected in plan.release_pins.items():
        _copy_asset(stage / name, payload / plan.release_path(name), expected)
    pub.validate_payload(plan, payload)
    pub.verify_trust(plan, payload, work)
    return plan, payload


def route_receipt(row, redirects, stream):
    """Bind streamed bytes to the checked policy without recording temporary URLs."""
    policy = row[_POLICY]
    check_route(policy, redirects)
    require(type(row["length"]) is int and 0 < row["length"] <= MAX_RELEASE_BYTES, "invalid target length")
    actual = pub.pin(stream, row["length"])
    require(actual == {"bytes": row["length"], "sha256": row["hashes"]["sha256"]},
            "delivery bytes differ from the signed target")
    return {"pin": actual, "policy_sha256": pub.sha(pub.encode(policy))}


def check_delivery(release, approved, observed, latest, pages, *, route_receipts):
    """Compare per-asset checks with the signed identities before switching Pages."""
    require(_version(release) > _version(pub.BRIDGE) and not missing_assets(release, approved, observed),
            "missing anonymous asset verification")
    require(isinstance(latest, dict) and latest.keys() == pub.PLATFORMS.keys(), "missing signed release")
    require(isinstance(route_receipts, dict) and route_receipts.keys() == latest.keys(),
            "missing route checks")
    pub.site_files(pages)
    urls = set()
    for platform, row in latest.items():
        pub.validate_target(platform, row, release, external=True)
        check_route(row[_POLICY])
        pin = approved[f"colvia-v{release}-{platform}.zip"]
        require(pin == {"bytes": row["length"], "sha256": row["hashes"]["sha256"]},
                "signed asset differs from the approved download")
        policy = row[_POLICY]
        require(policy["url"] not in urls and _matches_receipt(row, route_receipts[platform]),
                "stale or ambiguous route")
        urls.add(policy["url"])
        require(all(p["sha256"] != pin["sha256"] for p in pages.values()),
                "external ZIP must not be present on Pages")
