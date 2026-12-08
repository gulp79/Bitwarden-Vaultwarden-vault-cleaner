"""
Core migliorato per Bitwarden/Vaultwarden Vault Cleaner.

Miglioramenti rispetto alla versione originale:
- Determinismo garantito (stable sort timezone-aware)
- Idempotenza garantita (convergenza a punto fisso per gruppo)
- Normalizzazione parametrica
- Registro decisionale (explainability)
- Metriche estese
- Politiche di merge configurabili
- Validazione rigorosa di input cifrati/malformati e scritture atomiche

Author: Principal Engineer Review
Date: 2026-01-29
"""

from copy import deepcopy
import json
import os
import shutil
import datetime
import tempfile
from typing import Callable, Optional, Dict, Any, List, Tuple, Set
from dataclasses import dataclass, field, asdict
from enum import Enum

from vw_normalization import (
    NormalizationLevel,
    generate_grouping_key,
    extract_uris_normalized,
    get_uri_normalizer,
)


# =============================================================================
# CONFIGURATION & ENUMS
# =============================================================================

class MergePolicy(Enum):
    """Politiche di merge per URI."""
    STRICT = "strict"          # Richiede almeno 1 URI in comune
    LENIENT = "lenient"        # Merge se URI condivise o almeno uno senza URI (non unisce URI disgiunte)
    EMPTY_ONLY = "empty_only"  # Merge solo se almeno uno ha URI vuote


class OperationCancelledError(Exception):
    """Sollevata quando l'operazione viene annullata dal chiamante."""


@dataclass
class CleanerConfig:
    """Configurazione del cleaner."""
    # Normalizzazione
    normalization_level: NormalizationLevel = NormalizationLevel.MIN
    
    # Politiche merge
    merge_policy: MergePolicy = MergePolicy.LENIENT
    
    # Comportamenti
    require_shared_uri: bool = False  # Se True, forza STRICT
    preserve_all_metadata: bool = False  # Preserva anche metadati slave (favorite, folderId)
    
    # Output
    enable_explain: bool = False  # Genera registro decisionale
    enable_dry_run: bool = False  # Non scrive alcun file su disco, solo simula
    compact_json: bool = False    # Se True scrive JSON compatto senza indentazione
    
    # Note separator
    notes_separator: str = "\n\n--- MERGED NOTES ---\n"
    
    def __post_init__(self):
        # Enforce strict if required
        if self.require_shared_uri:
            self.merge_policy = MergePolicy.STRICT


# =============================================================================
# ATOMIC FILE & PATH HELPERS
# =============================================================================

def _norm_path(path: str) -> str:
    """Normalizza un percorso per confronti affidabili su collisioni/symlink."""
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _atomic_write_text(filepath: str, content: str) -> None:
    """Scrive testo su file in modo atomico (temp nella stessa directory + os.replace)."""
    abs_target = os.path.abspath(filepath)
    target_dir = os.path.dirname(abs_target) or "."
    base_name = os.path.basename(abs_target) or "output"
    tmp_path: Optional[str] = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_dir,
            prefix=f".{base_name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())

        if os.name != "nt":
            os.chmod(tmp_path, 0o600)

        os.replace(tmp_path, abs_target)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _atomic_write_json(filepath: str, obj: Any, compact: bool = False) -> None:
    """Serializza JSON e scrive su file in modo atomico."""
    abs_target = os.path.abspath(filepath)
    target_dir = os.path.dirname(abs_target) or "."
    base_name = os.path.basename(abs_target) or "output"
    tmp_path: Optional[str] = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_dir,
            prefix=f".{base_name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            if compact:
                json.dump(obj, tmp_file, ensure_ascii=False, separators=(",", ":"))
            else:
                json.dump(obj, tmp_file, indent=2, ensure_ascii=False)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())

        if os.name != "nt":
            os.chmod(tmp_path, 0o600)

        os.replace(tmp_path, abs_target)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# =============================================================================
# DECISION TRACKING
# =============================================================================

@dataclass
class MergeDecision:
    """Rappresenta una decisione di merge."""
    timestamp: str
    master_id: str
    master_name: str
    slave_id: str
    slave_name: str
    decision: str  # "merged" | "kept_separate"
    reason: str
    shared_uris: List[str] = field(default_factory=list)
    merged_fields: List[str] = field(default_factory=list)
    notes: Optional[str] = None


class DecisionLog:
    """Registro delle decisioni di merge."""
    
    def __init__(self):
        self.decisions: List[MergeDecision] = []
    
    def add_merge(self, master: dict, slave: dict, reason: str, 
                  shared_uris: List[str], merged_fields: List[str],
                  notes: Optional[str] = None):
        """Registra una decisione di merge."""
        decision = MergeDecision(
            timestamp=datetime.datetime.now().isoformat(),
            master_id=str(master.get("id") or "unknown"),
            master_name=str(master.get("name") or "unnamed"),
            slave_id=str(slave.get("id") or "unknown"),
            slave_name=str(slave.get("name") or "unnamed"),
            decision="merged",
            reason=reason,
            shared_uris=shared_uris,
            merged_fields=merged_fields,
            notes=notes,
        )
        self.decisions.append(decision)
    
    def add_kept_separate(self, item1: dict, item2: dict, reason: str):
        """Registra una decisione di NON merge."""
        decision = MergeDecision(
            timestamp=datetime.datetime.now().isoformat(),
            master_id=str(item1.get("id") or "unknown"),
            master_name=str(item1.get("name") or "unnamed"),
            slave_id=str(item2.get("id") or "unknown"),
            slave_name=str(item2.get("name") or "unnamed"),
            decision="kept_separate",
            reason=reason,
        )
        self.decisions.append(decision)
    
    def to_json(self, compact: bool = False) -> str:
        """Serializza in JSON."""
        if compact:
            return json.dumps(
                [asdict(d) for d in self.decisions],
                ensure_ascii=False,
                separators=(",", ":"),
            )
        return json.dumps(
            [asdict(d) for d in self.decisions],
            indent=2,
            ensure_ascii=False
        )
    
    def save(self, filepath: str, compact: bool = False):
        """Salva su file in modo atomico."""
        _atomic_write_text(filepath, self.to_json(compact=compact))


# =============================================================================
# STATISTICS
# =============================================================================

@dataclass
class CleanerStats:
    """Statistiche estese dell'operazione di pulizia."""
    # Conteggi base
    total_start: int = 0
    total_end: int = 0
    removed: int = 0
    
    # Gruppi
    groups_analyzed: int = 0
    groups_merged: int = 0
    groups_kept_separate: int = 0
    
    # Merge details
    merges_count: int = 0
    uri_collisions_avoided: int = 0  # Coppie con URI disgiunte NON mergiate
    totp_preserved: int = 0
    notes_concatenated: int = 0
    
    # Performance
    processing_time_ms: int = 0
    
    # Files
    output_file: str = ""
    deleted_file: str = ""
    log_file: str = ""
    decision_log_file: str = ""
    
    def to_dict(self) -> dict:
        """Converte in dizionario."""
        return asdict(self)
    
    def summary_text(self) -> str:
        """Genera un riassunto testuale."""
        lines = [
            "=" * 60,
            "VAULT CLEANER - SUMMARY",
            "=" * 60,
            f"Total items (start):        {self.total_start}",
            f"Total items (end):          {self.total_end}",
            f"Items removed:              {self.removed}",
            f"",
            f"Groups analyzed:            {self.groups_analyzed}",
            f"Groups merged:              {self.groups_merged}",
            f"Groups kept separate:       {self.groups_kept_separate}",
            f"",
            f"Merge operations:           {self.merges_count}",
            f"URI collisions avoided:     {self.uri_collisions_avoided}",
            f"TOTP seeds preserved:       {self.totp_preserved}",
            f"Notes concatenated:         {self.notes_concatenated}",
            f"",
            f"Processing time:            {self.processing_time_ms} ms",
            f"",
            f"Output files:",
            f"  - Cleaned:  {self.output_file or '(not written - dry run)'}",
            f"  - Deleted:  {self.deleted_file or '(not written - dry run)'}",
            f"  - Log:      {self.log_file or '(not written - dry run)'}",
        ]
        
        if self.decision_log_file:
            lines.append(f"  - Decisions: {self.decision_log_file}")
        
        lines.append("=" * 60)
        return "\n".join(lines)


# =============================================================================
# STABLE SORTING & VALIDATION
# =============================================================================

def _parse_iso_date_key(val: Any) -> Tuple[int, float, str]:
    """
    Converte un timestamp ISO-8601 in una chiave omogenea e confrontabile (UTC).
    Gestisce in sicurezza None, tipi non-stringa, 'Z' e offset timezone diversi.
    """
    if not isinstance(val, str):
        return (0, 0.0, "")
    s = val.strip()
    if not s:
        return (0, 0.0, "")
    iso_s = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.datetime.fromisoformat(iso_s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        else:
            dt = dt.astimezone(datetime.timezone.utc)
        return (1, dt.timestamp(), s)
    except ValueError:
        return (0, 0.0, s)


def stable_sort_key(item: dict) -> Tuple:
    """
    Genera una chiave di ordinamento deterministico per la selezione del master.
    
    Criteri (in ordine):
    1. revisionDate (più recente = preferito, normalizzato in UTC)
    2. creationDate (più recente = preferito se revision uguale)
    3. ID (lessicografico come tie-breaker finale)
    
    Returns:
        Tupla ordinabile
    """
    revision = _parse_iso_date_key(item.get("revisionDate"))
    creation = _parse_iso_date_key(item.get("creationDate"))
    raw_id = item.get("id")
    item_id = str(raw_id) if raw_id is not None else ""
    
    return (revision, creation, item_id)


def _validate_vault_data(data: Any) -> List[dict]:
    """Valida la struttura base di un export Bitwarden/Vaultwarden in chiaro."""
    if not isinstance(data, dict):
        raise ValueError("Il file JSON deve avere un oggetto radice (dict).")
    if data.get("encrypted") is True:
        raise ValueError(
            "Export Bitwarden/Vaultwarden cifrato non supportato: esportare il vault in JSON non cifrato."
        )
    if "items" not in data:
        raise ValueError("Il file JSON non contiene il campo obbligatorio 'items'.")
    items = data.get("items")
    if not isinstance(items, list):
        raise ValueError("Il campo 'items' del JSON deve essere una lista.")
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(
                f"Elemento non valido in 'items' all'indice {idx}: atteso oggetto JSON (dict)."
            )
    return items


# =============================================================================
# MERGE LOGIC
# =============================================================================

def _canonical_json(obj: Any) -> str:
    """Rappresentazione JSON canonica per deduplicazione senza perdita."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _safe_int(val: Any, default: int = 0) -> int:
    """Conversione sicura a int per campi come reprompt."""
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


_KNOWN_ITEM_KEYS = frozenset({
    "id", "object", "type", "name", "notes", "favorite", "folderId",
    "organizationId", "collectionIds", "reprompt", "fields",
    "passwordHistory", "attachments", "deletedDate", "creationDate",
    "revisionDate", "login", "reasonForDeletion",
})

_KNOWN_LOGIN_KEYS = frozenset({
    "username", "password", "totp", "passwordRevisionDate",
    "fido2Credentials", "uris",
})


def merge_items_advanced(
    master: dict,
    slave: dict,
    config: CleanerConfig,
    master_uris_norm: Optional[Set[str]] = None,
) -> Tuple[dict, List[str]]:
    """
    Merge avanzato di due item preservando tutti i campi schema Bitwarden/Vaultwarden.
    
    Args:
        master: Item master (verrà modificato)
        slave: Item da mergiare in master
        config: Configurazione
        master_uris_norm: Set opzionale precalcolato di URI normalizzate del master
    
    Returns:
        Tupla (master_updated, merged_fields)
    """
    merged_fields: List[str] = []

    if not isinstance(master.get("login"), dict):
        master["login"] = {}
    master_login: Dict[str, Any] = master["login"]
    raw_slave_login = slave.get("login")
    slave_login: Dict[str, Any] = raw_slave_login if isinstance(raw_slave_login, dict) else {}

    # 1) URIs - Unione insiemistica con preservazione di login.uris[].match
    uri_normalizer = get_uri_normalizer(config.normalization_level)
    if not isinstance(master_login.get("uris"), list):
        master_login["uris"] = []
    master_uris_list = master_login["uris"]

    master_by_norm: Dict[str, List[dict]] = {}
    computed_norms: Set[str] = set()
    for u_obj in master_uris_list:
        if isinstance(u_obj, dict):
            raw_u = u_obj.get("uri")
            if isinstance(raw_u, str) and raw_u.strip():
                norm_u = uri_normalizer(raw_u)
                if norm_u:
                    master_by_norm.setdefault(norm_u, []).append(u_obj)
                    computed_norms.add(norm_u)

    if master_uris_norm is None:
        master_uris_norm = computed_norms

    uris_changed = False
    raw_slave_uris = slave_login.get("uris")
    slave_uris_list: List[Any] = raw_slave_uris if isinstance(raw_slave_uris, list) else []
    for u_obj in slave_uris_list:
        if not isinstance(u_obj, dict):
            continue
        uri_str = u_obj.get("uri")
        if not isinstance(uri_str, str) or not uri_str.strip():
            continue
        norm_u = uri_normalizer(uri_str)
        if not norm_u:
            continue

        if norm_u not in master_by_norm:
            copied_u = deepcopy(u_obj)
            master_uris_list.append(copied_u)
            master_by_norm[norm_u] = [copied_u]
            master_uris_norm.add(norm_u)
            uris_changed = True
        else:
            slave_match = u_obj.get("match")
            if slave_match is not None:
                existing_entries = master_by_norm[norm_u]
                if all(e.get("match") is None for e in existing_entries):
                    existing_entries[0]["match"] = slave_match
                    uris_changed = True
                elif all(e.get("match") != slave_match for e in existing_entries):
                    copied_u = deepcopy(u_obj)
                    master_uris_list.append(copied_u)
                    existing_entries.append(copied_u)
                    uris_changed = True

    if uris_changed:
        merged_fields.append("uris")

    # 2) Notes - Concatenazione
    slave_notes = slave.get("notes")
    master_notes = master.get("notes")
    if isinstance(slave_notes, str) and slave_notes and slave_notes != master_notes:
        if isinstance(master_notes, str) and master_notes:
            master["notes"] = master_notes + config.notes_separator + slave_notes
        else:
            master["notes"] = slave_notes
        merged_fields.append("notes")

    # 3) TOTP - Preservazione conservativa
    m_totp = master_login.get("totp")
    s_totp = slave_login.get("totp")
    m_totp_has = isinstance(m_totp, str) and bool(m_totp.strip())
    s_totp_has = isinstance(s_totp, str) and bool(s_totp.strip())
    if not m_totp_has and s_totp_has:
        master_login["totp"] = s_totp
        merged_fields.append("totp")

    # 4) Custom fields - Unione senza duplicati
    slave_fields = slave.get("fields")
    if isinstance(slave_fields, list) and slave_fields:
        if not isinstance(master.get("fields"), list):
            master["fields"] = []
        seen_fields = {_canonical_json(f) for f in master["fields"]}
        fields_added = False
        for f_obj in slave_fields:
            sig = _canonical_json(f_obj)
            if sig not in seen_fields:
                master["fields"].append(deepcopy(f_obj))
                seen_fields.add(sig)
                fields_added = True
        if fields_added:
            merged_fields.append("fields")

    # 5) Password history - Unione deduplicata ordinata per lastUsedDate decrescente
    slave_history = slave.get("passwordHistory")
    if isinstance(slave_history, list) and slave_history:
        if not isinstance(master.get("passwordHistory"), list):
            master["passwordHistory"] = []
        seen_hist = {
            (h.get("password"), h.get("lastUsedDate")) if isinstance(h, dict) else _canonical_json(h)
            for h in master["passwordHistory"]
        }
        hist_added = False
        for h_obj in slave_history:
            key = (
                (h_obj.get("password"), h_obj.get("lastUsedDate"))
                if isinstance(h_obj, dict)
                else _canonical_json(h_obj)
            )
            if key not in seen_hist:
                master["passwordHistory"].append(deepcopy(h_obj))
                seen_hist.add(key)
                hist_added = True
        if hist_added:
            master["passwordHistory"].sort(
                key=lambda h: _parse_iso_date_key(h.get("lastUsedDate")) if isinstance(h, dict) else (0, 0.0, ""),
                reverse=True,
            )
            merged_fields.append("passwordHistory")

    # 6) Collection IDs - Unione preservando ordine
    slave_collections = slave.get("collectionIds")
    if isinstance(slave_collections, list) and slave_collections:
        if not isinstance(master.get("collectionIds"), list):
            master["collectionIds"] = []
        seen_cols = set(master["collectionIds"])
        cols_added = False
        for cid in slave_collections:
            if cid not in seen_cols:
                master["collectionIds"].append(cid)
                seen_cols.add(cid)
                cols_added = True
        if cols_added:
            merged_fields.append("collectionIds")

    # 7) FIDO2 passkeys - Unione deduplicata
    slave_fido = slave_login.get("fido2Credentials")
    if isinstance(slave_fido, list) and slave_fido:
        if not isinstance(master_login.get("fido2Credentials"), list):
            master_login["fido2Credentials"] = []
        seen_fido = {
            (c.get("credentialId") or _canonical_json(c)) if isinstance(c, dict) else _canonical_json(c)
            for c in master_login["fido2Credentials"]
        }
        fido_added = False
        for cred in slave_fido:
            key = (
                (cred.get("credentialId") or _canonical_json(cred))
                if isinstance(cred, dict)
                else _canonical_json(cred)
            )
            if key not in seen_fido:
                master_login["fido2Credentials"].append(deepcopy(cred))
                seen_fido.add(key)
                fido_added = True
        if fido_added:
            merged_fields.append("fido2Credentials")

    # 8) Attachments - Unione deduplicata
    slave_attachments = slave.get("attachments")
    if isinstance(slave_attachments, list) and slave_attachments:
        if not isinstance(master.get("attachments"), list):
            master["attachments"] = []
        seen_att = {
            (a.get("id") or _canonical_json(a)) if isinstance(a, dict) else _canonical_json(a)
            for a in master["attachments"]
        }
        att_added = False
        for att in slave_attachments:
            key = (
                (att.get("id") or _canonical_json(att))
                if isinstance(att, dict)
                else _canonical_json(att)
            )
            if key not in seen_att:
                master["attachments"].append(deepcopy(att))
                seen_att.add(key)
                att_added = True
        if att_added:
            merged_fields.append("attachments")

    # 9) Reprompt - Mantieni il livello più restrittivo
    m_reprompt = _safe_int(master.get("reprompt"), 0)
    s_reprompt = _safe_int(slave.get("reprompt"), 0)
    if s_reprompt > m_reprompt:
        master["reprompt"] = s_reprompt
        merged_fields.append("reprompt")

    # 10) login.passwordRevisionDate - Mantieni la più recente
    s_prd = slave_login.get("passwordRevisionDate")
    if isinstance(s_prd, str) and s_prd.strip():
        m_prd = master_login.get("passwordRevisionDate")
        if _parse_iso_date_key(s_prd) > _parse_iso_date_key(m_prd):
            master_login["passwordRevisionDate"] = s_prd
            merged_fields.append("passwordRevisionDate")

    # 11) Metadati opzionali (favorite, folderId)
    if config.preserve_all_metadata:
        if slave.get("favorite") and not master.get("favorite"):
            master["favorite"] = True
            merged_fields.append("favorite")
        if slave.get("folderId") and not master.get("folderId"):
            master["folderId"] = slave["folderId"]
            merged_fields.append("folderId")

    # 12) Eventuali campi extra sconosciuti (es. estensioni Vaultwarden)
    for key, val in slave.items():
        if key not in _KNOWN_ITEM_KEYS and val is not None:
            if key not in master or master[key] is None:
                master[key] = deepcopy(val)
                merged_fields.append(key)

    for key, val in slave_login.items():
        if key not in _KNOWN_LOGIN_KEYS and val is not None:
            if key not in master_login or master_login[key] is None:
                master_login[key] = deepcopy(val)
                merged_fields.append(f"login.{key}")

    return master, merged_fields


def should_merge_items(
    master: dict,
    candidate: dict,
    config: CleanerConfig,
    master_uris: Optional[Set[str]] = None,
    candidate_uris: Optional[Set[str]] = None,
) -> Tuple[bool, str]:
    """
    Determina se due item devono essere mergiati.
    
    Blocca sempre il merge automatico in caso di:
    - organizationId diverso (personale vs org o org diverse)
    - TOTP non vuoti e diversi tra master e candidate
    
    Args:
        master: Item master
        candidate: Item candidato
        config: Configurazione
        master_uris: Set opzionale precalcolato di URI normalizzate del master
        candidate_uris: Set opzionale precalcolato di URI normalizzate del candidate
    
    Returns:
        Tupla (should_merge: bool, reason: str)
    """
    # Guardia organizzazione: mai fondere item appartenenti a contesti diversi
    if master.get("organizationId") != candidate.get("organizationId"):
        return False, "conflicting_organization"

    # Guardia TOTP: mai scartare silenziosamente un TOTP distinto
    raw_m_login = master.get("login")
    raw_c_login = candidate.get("login")
    m_login: Dict[str, Any] = raw_m_login if isinstance(raw_m_login, dict) else {}
    c_login: Dict[str, Any] = raw_c_login if isinstance(raw_c_login, dict) else {}
    m_totp = m_login.get("totp")
    c_totp = c_login.get("totp")
    m_totp_s = m_totp.strip() if isinstance(m_totp, str) else ""
    c_totp_s = c_totp.strip() if isinstance(c_totp, str) else ""
    if m_totp_s and c_totp_s and m_totp_s != c_totp_s:
        return False, "conflicting_totp"

    if master_uris is None:
        master_uris = extract_uris_normalized(master, config.normalization_level)
    if candidate_uris is None:
        candidate_uris = extract_uris_normalized(candidate, config.normalization_level)
    
    # Applica politica di merge
    if config.merge_policy == MergePolicy.STRICT:
        if not master_uris or not candidate_uris:
            return False, "empty_uris_strict_mode"
        if master_uris.isdisjoint(candidate_uris):
            return False, "disjoint_uris"
        return True, "shared_uri_match"
    
    elif config.merge_policy == MergePolicy.LENIENT:
        if not master_uris or not candidate_uris or not master_uris.isdisjoint(candidate_uris):
            return True, "lenient_policy"
        else:
            return False, "disjoint_uris_lenient"
    
    elif config.merge_policy == MergePolicy.EMPTY_ONLY:
        if not master_uris or not candidate_uris:
            return True, "empty_uris_allowed"
        else:
            return False, "both_have_uris"
    
    return False, "unknown_policy"


# =============================================================================
# MAIN CLEANING FUNCTION
# =============================================================================

def clean_vault_advanced(
    input_file: str,
    output_file: Optional[str] = None,
    deleted_file: Optional[str] = None,
    log_file: Optional[str] = None,
    decision_log_file: Optional[str] = None,
    config: Optional[CleanerConfig] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> CleanerStats:
    """
    Funzione principale di pulizia avanzata.
    
    Args:
        input_file: Path del file JSON di input
        output_file: Path del file di output (opzionale)
        deleted_file: Path del file elementi eliminati (opzionale)
        log_file: Path del file di log (opzionale)
        decision_log_file: Path del decision log JSON (opzionale)
        config: Configurazione (opzionale, usa default se None)
        log_cb: Callback per logging (opzionale)
        progress_cb: Callback per progresso (opzionale)
        cancel_check: Callback booleana opzionale per annullamento cooperativo
    
    Returns:
        CleanerStats con statistiche dettagliate
    """
    start_time = datetime.datetime.now()
    
    # Setup configurazione
    if config is None:
        config = CleanerConfig()

    # Validazione input file immediata
    if not os.path.exists(input_file):
        raise FileNotFoundError(f"File di input '{input_file}' non trovato.")
    if not os.path.isfile(input_file):
        raise ValueError(f"Il percorso di input '{input_file}' non è un file regolare.")

    # Setup paths
    date_suffix = datetime.datetime.now().strftime("%Y%m%d")
    if output_file is None:
        output_file = f"bitwarden_cleaned_{date_suffix}.json"
    if deleted_file is None:
        deleted_file = f"bitwarden_deleted_{date_suffix}.json"
    if log_file is None:
        log_file = f"merge_log_{date_suffix}.txt"
    if decision_log_file is None and config.enable_explain:
        decision_log_file = f"merge_decisions_{date_suffix}.json"

    # Validazione collisioni di percorso e directory di destinazione prima di qualsiasi scrittura
    if not config.enable_dry_run:
        path_roles: List[Tuple[str, str]] = [
            ("input_file", input_file),
            ("output_file", output_file),
            ("deleted_file", deleted_file),
            ("log_file", log_file),
        ]
        if config.enable_explain and decision_log_file:
            path_roles.append(("decision_log_file", decision_log_file))

        seen_paths: Dict[str, str] = {}
        for role_name, path_val in path_roles:
            norm = _norm_path(path_val)
            if norm in seen_paths:
                raise ValueError(
                    f"Collisione di percorso non consentita: '{role_name}' ({path_val}) "
                    f"coincide con '{seen_paths[norm]}'."
                )
            seen_paths[norm] = role_name

            if role_name != "input_file":
                parent_dir = os.path.dirname(os.path.abspath(path_val)) or "."
                if not os.path.isdir(parent_dir):
                    raise FileNotFoundError(
                        f"La directory di destinazione per '{role_name}' non esiste: {parent_dir}"
                    )

    # Carica e valida JSON prima di creare il backup (.bak)
    with open(input_file, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError as e:
            raise ValueError(f"Il file non è un JSON valido: {e}")

    items = _validate_vault_data(data)

    # Setup stats e decision log
    if config.enable_dry_run:
        stats = CleanerStats(
            output_file="",
            deleted_file="",
            log_file="",
            decision_log_file="",
        )
    else:
        stats = CleanerStats(
            output_file=output_file,
            deleted_file=deleted_file,
            log_file=log_file,
            decision_log_file=decision_log_file or "",
        )

    decision_log = DecisionLog() if config.enable_explain else None
    log_buffer: List[str] = []

    def _log(msg: str):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        if not config.enable_dry_run:
            log_buffer.append(line)
        if log_cb:
            log_cb(line)

    def _flush_logs():
        if config.enable_dry_run or not log_buffer:
            return
        with open(log_file, "a", encoding="utf-8") as lf:
            lf.write("\n".join(log_buffer) + "\n")
        if os.name != "nt":
            os.chmod(log_file, 0o600)

    try:
        if cancel_check and cancel_check():
            raise OperationCancelledError("Operazione annullata dall'utente.")

        _log("=== Bitwarden/Vaultwarden Cleaner (ADVANCED) ===")
        _log(f"Normalization level: {config.normalization_level.value}")
        _log(f"Merge policy: {config.merge_policy.value}")
        _log(f"Dry run: {config.enable_dry_run}")
        if not config.enable_dry_run and os.name == "nt":
            _log(
                "Nota sicurezza Windows: os.chmod(0600) non restringe le ACL NTFS; "
                "assicurarsi che la cartella di destinazione abbia permessi privati per l'utente."
            )

        # Backup (solo dopo che input, path e JSON sono stati validati)
        if not config.enable_dry_run:
            timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_name = f"{input_file}.{timestamp}.bak"
            shutil.copy2(input_file, backup_name)
            if os.name != "nt":
                os.chmod(backup_name, 0o600)
            _log(f"Backup di sicurezza creato: {backup_name}")

        stats.total_start = len(items)
        _log(f"Caricati {stats.total_start} elementi.")

        if progress_cb:
            progress_cb(0, stats.total_start)

        # Raggruppamento O(N)
        grouped_logins: Dict[Tuple[str, str], List[dict]] = {}
        kept_items: List[dict] = []
        deleted_items_list: List[dict] = []

        for idx, item in enumerate(items, start=1):
            if cancel_check and idx % 200 == 0 and cancel_check():
                raise OperationCancelledError("Operazione annullata dall'utente.")

            # Non-login items → keep as-is
            if item.get("type") != 1:
                kept_items.append(item)
                continue

            # Genera chiave di raggruppamento
            key = generate_grouping_key(item, config.normalization_level)
            if key is None:
                # Login senza username/password validi → keep
                kept_items.append(item)
                continue

            grouped_logins.setdefault(key, []).append(item)

            if progress_cb and idx % 200 == 0:
                progress_cb(idx, stats.total_start)

        stats.groups_analyzed = len(grouped_logins)
        _log(f"Gruppi identificati: {stats.groups_analyzed}")

        # Deduplicazione per gruppo con convergenza a punto fisso (garantisce idempotenza)
        for g_idx, group in enumerate(grouped_logins.values(), start=1):
            if cancel_check and g_idx % 100 == 0 and cancel_check():
                raise OperationCancelledError("Operazione annullata dall'utente.")

            if len(group) == 1:
                kept_items.append(group[0])
                stats.groups_kept_separate += 1
                continue

            # Sort deterministico
            group.sort(key=stable_sort_key, reverse=True)

            # Precalcola URI normalizzate per ogni item del gruppo (caching)
            uri_cache: Dict[int, Set[str]] = {
                id(it): extract_uris_normalized(it, config.normalization_level)
                for it in group
            }

            active = list(group)
            group_merges = 0

            while True:
                changed = False
                next_active: List[dict] = []

                for candidate in active:
                    c_uris = uri_cache[id(candidate)]
                    merged_into_existing = False

                    for master_item in next_active:
                        m_uris = uri_cache[id(master_item)]
                        do_merge, reason = should_merge_items(
                            master_item,
                            candidate,
                            config,
                            master_uris=m_uris,
                            candidate_uris=c_uris,
                        )
                        if do_merge:
                            shared_uris_list = sorted(m_uris & c_uris) if (m_uris and c_uris) else []
                            _, merged_fields = merge_items_advanced(
                                master_item,
                                candidate,
                                config,
                                master_uris_norm=m_uris,
                            )

                            if "totp" in merged_fields:
                                stats.totp_preserved += 1
                            if "notes" in merged_fields:
                                stats.notes_concatenated += 1

                            candidate["reasonForDeletion"] = (
                                f"Merged into '{master_item.get('name')}' (Id: {master_item.get('id')})"
                            )
                            deleted_items_list.append(candidate)
                            stats.merges_count += 1
                            group_merges += 1
                            changed = True
                            merged_into_existing = True

                            if decision_log:
                                decision_log.add_merge(
                                    master_item,
                                    candidate,
                                    reason,
                                    shared_uris_list,
                                    merged_fields,
                                )
                            break

                    if not merged_into_existing:
                        next_active.append(candidate)

                active = next_active
                if not changed or len(active) <= 1:
                    break

            # Registra eventuali elementi rimasti separati nel gruppo
            if len(active) > 1:
                primary = active[0]
                p_uris = uri_cache[id(primary)]
                for other in active[1:]:
                    _, sep_reason = should_merge_items(
                        primary,
                        other,
                        config,
                        master_uris=p_uris,
                        candidate_uris=uri_cache[id(other)],
                    )
                    stats.uri_collisions_avoided += 1
                    if decision_log:
                        decision_log.add_kept_separate(primary, other, sep_reason)

            kept_items.extend(active)

            if group_merges > 0:
                stats.groups_merged += 1
                _log(
                    f"Gruppo mergiato: master_id='{active[0].get('id')}', "
                    f"merges={group_merges}"
                )
            else:
                stats.groups_kept_separate += 1

        stats.total_end = len(kept_items)
        stats.removed = len(deleted_items_list)

        if cancel_check and cancel_check():
            raise OperationCancelledError("Operazione annullata dall'utente.")

        # Salvataggio atomico
        if not config.enable_dry_run:
            data["items"] = kept_items

            _atomic_write_json(output_file, data, compact=config.compact_json)
            _atomic_write_json(deleted_file, deleted_items_list, compact=config.compact_json)

            if decision_log and decision_log_file:
                decision_log.save(decision_log_file, compact=config.compact_json)

            _log(f"File salvati: {output_file}, {deleted_file}")
            if decision_log_file:
                _log(f"Decision log: {decision_log_file}")
        else:
            _log("[DRY RUN] Nessun file scritto su disco.")

        # Calcola tempo
        end_time = datetime.datetime.now()
        stats.processing_time_ms = int((end_time - start_time).total_seconds() * 1000)

        _log("=== Operazione Completata ===")
        _log(stats.summary_text())

        if progress_cb:
            progress_cb(stats.total_start, stats.total_start)

        return stats
    finally:
        _flush_logs()
