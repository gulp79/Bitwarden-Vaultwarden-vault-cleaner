"""
Suite di test completa per Bitwarden/Vaultwarden Vault Cleaner.

Include:
- Unit tests per normalizzazione
- Unit tests per merge logic
- Property-based tests (idempotenza, no-loss, ecc.)
- Integration tests con dataset sintetici
- Test casi limite

Requirements:
    pip install pytest hypothesis

Usage:
    pytest test_vw_cleaner.py -v
    pytest test_vw_cleaner.py -v --hypothesis-show-statistics

Author: Principal Engineer Review
Date: 2026-01-29
"""

import pytest
import json
import tempfile
import os
from copy import deepcopy
from hypothesis import given, strategies as st, settings, assume

# Import moduli da testare
from vw_normalization import (
    normalize_username_min,
    normalize_username_std,
    normalize_uri_min,
    normalize_uri_std,
    normalize_password_min,
    get_password_normalizer,
    NormalizationLevel,
    generate_grouping_key,
    have_shared_uri,
)

from vw_cleaner_core import (
    clean_vault_advanced,
    CleanerConfig,
    MergePolicy,
    OperationCancelledError,
    stable_sort_key,
    merge_items_advanced,
    should_merge_items,
)


# =============================================================================
# UNIT TESTS - NORMALIZZAZIONE
# =============================================================================

class TestNormalizationUsername:
    """Test normalizzazione username."""
    
    def test_min_trim_whitespace(self):
        assert normalize_username_min("  user  ") == "user"
        assert normalize_username_min("\tuser\n") == "user"
    
    def test_min_preserve_case(self):
        assert normalize_username_min("User@Example.COM") == "User@Example.COM"
    
    def test_std_lowercase(self):
        assert normalize_username_std("User@Example.COM") == "user@example.com"
    
    def test_std_trim_and_lower(self):
        assert normalize_username_std("  User  ") == "user"


class TestNormalizationURI:
    """Test normalizzazione URI."""
    
    def test_min_trim(self):
        assert normalize_uri_min("  http://example.com  ") == "http://example.com"
    
    def test_min_lowercase(self):
        assert normalize_uri_min("HTTP://Example.COM") == "http://example.com"
    
    def test_min_remove_trailing_slash(self):
        assert normalize_uri_min("http://example.com/") == "http://example.com"
        assert normalize_uri_min("http://example.com/path/") == "http://example.com/path"
    
    def test_min_preserve_path(self):
        assert normalize_uri_min("http://example.com/Path") == "http://example.com/Path"
        assert normalize_uri_min("HTTP://Example.COM/Path?Token=AbC") == "http://example.com/Path?Token=AbC"

    def test_std_idn_punycode(self):
        assert normalize_uri_std("https://münchen.de/login") == normalize_uri_std(
            "https://xn--mnchen-3ya.de/login"
        )
    
    def test_std_remove_default_port(self):
        # HTTP default port 80
        result = normalize_uri_std("http://example.com:80")
        assert ":80" not in result
        
        # HTTPS default port 443
        result = normalize_uri_std("https://example.com:443")
        assert ":443" not in result
    
    def test_std_preserve_non_default_port(self):
        result = normalize_uri_std("http://example.com:8080")
        assert ":8080" in result
    
    def test_std_remove_fragment(self):
        result = normalize_uri_std("http://example.com/page#anchor")
        assert "#anchor" not in result
    
    def test_std_sort_query_string(self):
        result = normalize_uri_std("http://example.com?z=1&a=2")
        # Query dovrebbe essere ordinata
        assert "a=2" in result and "z=1" in result


class TestNormalizationPassword:
    """Test normalizzazione password."""

    def test_min_trim_only_legacy_helper(self):
        # Funzione legacy mantenuta per backward compatibility diretta
        assert normalize_password_min("  pass123  ") == "pass123"

    def test_default_password_normalizers_are_exact(self):
        for level in NormalizationLevel:
            norm = get_password_normalizer(level)
            assert norm("  pass123  ") == "  pass123  "
            assert norm("pass 123") == "pass 123"
            assert norm("Pass123") == "Pass123"


# =============================================================================
# UNIT TESTS - GROUPING & MATCHING
# =============================================================================

class TestGroupingKey:
    """Test generazione chiavi di raggruppamento."""
    
    def test_valid_login_item(self):
        item = {
            "type": 1,
            "login": {
                "username": "user@example.com",
                "password": "pass123"
            }
        }
        key = generate_grouping_key(item, NormalizationLevel.MIN)
        assert key is not None
        assert key == ("user@example.com", "pass123")
    
    def test_non_login_item(self):
        item = {
            "type": 2,  # Non-login
            "login": {"username": "user", "password": "pass"}
        }
        key = generate_grouping_key(item, NormalizationLevel.MIN)
        assert key is None
    
    def test_missing_username(self):
        item = {
            "type": 1,
            "login": {"password": "pass123"}
        }
        key = generate_grouping_key(item, NormalizationLevel.MIN)
        assert key is None
    
    def test_missing_password(self):
        item = {
            "type": 1,
            "login": {"username": "user@example.com"}
        }
        key = generate_grouping_key(item, NormalizationLevel.MIN)
        assert key is None
    
    def test_normalization_applied(self):
        item = {
            "type": 1,
            "login": {
                "username": "  User@Example.COM  ",
                "password": "  pass123  "
            }
        }
        # MIN: trim username only, password exact
        key_min = generate_grouping_key(item, NormalizationLevel.MIN)
        assert key_min == ("User@Example.COM", "  pass123  ")
        
        # STD: trim + lowercase username, password exact
        key_std = generate_grouping_key(item, NormalizationLevel.STD)
        assert key_std == ("user@example.com", "  pass123  ")

    def test_whitespace_only_username_excluded(self):
        item = {
            "type": 1,
            "login": {
                "username": "   ",
                "password": "secret",
            },
        }
        assert generate_grouping_key(item, NormalizationLevel.MIN) is None
        assert generate_grouping_key(item, NormalizationLevel.NONE) is None


class TestSharedURI:
    """Test rilevamento URI condivise."""
    
    def test_identical_uris(self):
        item1 = {
            "login": {
                "uris": [{"uri": "http://example.com"}]
            }
        }
        item2 = {
            "login": {
                "uris": [{"uri": "http://example.com"}]
            }
        }
        assert have_shared_uri(item1, item2, NormalizationLevel.MIN) is True
    
    def test_normalized_match(self):
        item1 = {
            "login": {
                "uris": [{"uri": "http://example.com/"}]
            }
        }
        item2 = {
            "login": {
                "uris": [{"uri": "HTTP://Example.COM"}]
            }
        }
        # MIN normalizzazione dovrebbe farli matchare
        assert have_shared_uri(item1, item2, NormalizationLevel.MIN) is True
    
    def test_disjoint_uris(self):
        item1 = {
            "login": {
                "uris": [{"uri": "http://example.com"}]
            }
        }
        item2 = {
            "login": {
                "uris": [{"uri": "http://other.com"}]
            }
        }
        assert have_shared_uri(item1, item2, NormalizationLevel.MIN) is False
    
    def test_empty_uris(self):
        item1 = {"login": {"uris": []}}
        item2 = {"login": {"uris": [{"uri": "http://example.com"}]}}
        assert have_shared_uri(item1, item2, NormalizationLevel.MIN) is False
    
    def test_multiple_uris_partial_match(self):
        item1 = {
            "login": {
                "uris": [
                    {"uri": "http://example.com"},
                    {"uri": "http://other.com"}
                ]
            }
        }
        item2 = {
            "login": {
                "uris": [
                    {"uri": "http://different.com"},
                    {"uri": "http://example.com"}  # Match su questo
                ]
            }
        }
        assert have_shared_uri(item1, item2, NormalizationLevel.MIN) is True


# =============================================================================
# UNIT TESTS - MERGE LOGIC
# =============================================================================

class TestStableSort:
    """Test ordinamento deterministico."""
    
    def test_sort_by_revision_date(self):
        items = [
            {"id": "1", "revisionDate": "2024-01-01T00:00:00Z"},
            {"id": "2", "revisionDate": "2024-01-02T00:00:00Z"},
            {"id": "3", "revisionDate": "2024-01-03T00:00:00Z"},
        ]
        items.sort(key=stable_sort_key, reverse=True)
        assert items[0]["id"] == "3"  # Più recente
        assert items[1]["id"] == "2"
        assert items[2]["id"] == "1"
    
    def test_tie_break_by_id(self):
        items = [
            {"id": "c", "revisionDate": "2024-01-01T00:00:00Z"},
            {"id": "a", "revisionDate": "2024-01-01T00:00:00Z"},
            {"id": "b", "revisionDate": "2024-01-01T00:00:00Z"},
        ]
        items.sort(key=stable_sort_key, reverse=True)
        # Con reverse=True e stessa revisionDate, l'ordine è c > b > a
        assert items[0]["id"] == "c"
        assert items[1]["id"] == "b"
        assert items[2]["id"] == "a"


class TestMergeItems:
    """Test merge di item."""
    
    def setup_method(self):
        """Setup per ogni test."""
        self.config = CleanerConfig()
    
    def test_merge_uris(self):
        master = {
            "id": "master",
            "name": "Master",
            "login": {
                "username": "user",
                "password": "pass",
                "uris": [{"uri": "http://example.com"}]
            }
        }
        slave = {
            "id": "slave",
            "name": "Slave",
            "login": {
                "username": "user",
                "password": "pass",
                "uris": [{"uri": "http://other.com"}]
            }
        }
        
        result, fields = merge_items_advanced(master, slave, self.config)
        
        assert "uris" in fields
        assert len(result["login"]["uris"]) == 2
        uris = [u["uri"] for u in result["login"]["uris"]]
        assert "http://example.com" in uris
        assert "http://other.com" in uris
    
    def test_merge_notes(self):
        master = {
            "id": "master",
            "name": "Master",
            "notes": "Master notes",
            "login": {"username": "u", "password": "p", "uris": []}
        }
        slave = {
            "id": "slave",
            "name": "Slave",
            "notes": "Slave notes",
            "login": {"username": "u", "password": "p", "uris": []}
        }
        
        result, fields = merge_items_advanced(master, slave, self.config)
        
        assert "notes" in fields
        assert "Master notes" in result["notes"]
        assert "Slave notes" in result["notes"]
        assert "MERGED NOTES" in result["notes"]
    
    def test_merge_totp_empty_master(self):
        master = {
            "id": "master",
            "name": "Master",
            "login": {"username": "u", "password": "p", "uris": []}
        }
        slave = {
            "id": "slave",
            "name": "Slave",
            "login": {
                "username": "u",
                "password": "p",
                "uris": [],
                "totp": "otpauth://totp/..."
            }
        }
        
        result, fields = merge_items_advanced(master, slave, self.config)
        
        assert "totp" in fields
        assert result["login"]["totp"] == "otpauth://totp/..."
    
    def test_no_merge_totp_both_present(self):
        master = {
            "id": "master",
            "name": "Master",
            "login": {
                "username": "u",
                "password": "p",
                "uris": [],
                "totp": "otpauth://totp/master"
            }
        }
        slave = {
            "id": "slave",
            "name": "Slave",
            "login": {
                "username": "u",
                "password": "p",
                "uris": [],
                "totp": "otpauth://totp/slave"
            }
        }
        
        result, fields = merge_items_advanced(master, slave, self.config)
        
        # TOTP del master deve essere preservato
        assert result["login"]["totp"] == "otpauth://totp/master"
        assert "totp" not in fields  # Non è stato mergiato


class TestShouldMerge:
    """Test decisioni di merge."""
    
    def test_strict_policy_with_shared_uri(self):
        config = CleanerConfig(merge_policy=MergePolicy.STRICT)
        
        master = {
            "login": {
                "username": "u",
                "password": "p",
                "uris": [{"uri": "http://example.com"}]
            }
        }
        candidate = {
            "login": {
                "username": "u",
                "password": "p",
                "uris": [{"uri": "http://example.com"}]
            }
        }
        
        should_merge, reason = should_merge_items(master, candidate, config)
        assert should_merge is True
        assert "shared_uri" in reason
    
    def test_strict_policy_disjoint_uris(self):
        config = CleanerConfig(merge_policy=MergePolicy.STRICT)
        
        master = {
            "login": {
                "username": "u",
                "password": "p",
                "uris": [{"uri": "http://example.com"}]
            }
        }
        candidate = {
            "login": {
                "username": "u",
                "password": "p",
                "uris": [{"uri": "http://other.com"}]
            }
        }
        
        should_merge, reason = should_merge_items(master, candidate, config)
        assert should_merge is False
        assert "disjoint" in reason
    
    def test_strict_policy_empty_uris(self):
        config = CleanerConfig(merge_policy=MergePolicy.STRICT)
        
        master = {
            "login": {"username": "u", "password": "p", "uris": []}
        }
        candidate = {
            "login": {
                "username": "u",
                "password": "p",
                "uris": [{"uri": "http://example.com"}]
            }
        }
        
        should_merge, reason = should_merge_items(master, candidate, config)
        assert should_merge is False
        assert "empty" in reason
    
    def test_lenient_policy_disjoint(self):
        config = CleanerConfig(merge_policy=MergePolicy.LENIENT)
        
        master = {
            "login": {
                "username": "u",
                "password": "p",
                "uris": [{"uri": "http://example.com"}]
            }
        }
        candidate = {
            "login": {
                "username": "u",
                "password": "p",
                "uris": [{"uri": "http://other.com"}]
            }
        }
        
        should_merge, reason = should_merge_items(master, candidate, config)
        # LENIENT con URI disgiunte → NON merge (comportamento originale)
        assert should_merge is False

    def test_conflicting_totp_blocked(self):
        config = CleanerConfig(merge_policy=MergePolicy.LENIENT)
        master = {
            "login": {
                "username": "u",
                "password": "p",
                "totp": "SEED_A",
                "uris": [{"uri": "https://example.com"}],
            }
        }
        candidate = {
            "login": {
                "username": "u",
                "password": "p",
                "totp": "SEED_B",
                "uris": [{"uri": "https://example.com"}],
            }
        }
        should_merge, reason = should_merge_items(master, candidate, config)
        assert should_merge is False
        assert reason == "conflicting_totp"

    def test_matching_totp_allowed(self):
        config = CleanerConfig(merge_policy=MergePolicy.LENIENT)
        master = {
            "login": {
                "username": "u",
                "password": "p",
                "totp": "SEED_SAME",
                "uris": [{"uri": "https://example.com"}],
            }
        }
        candidate = {
            "login": {
                "username": "u",
                "password": "p",
                "totp": "SEED_SAME",
                "uris": [{"uri": "https://example.com"}],
            }
        }
        should_merge, reason = should_merge_items(master, candidate, config)
        assert should_merge is True

    def test_conflicting_organization_blocked(self):
        config = CleanerConfig(merge_policy=MergePolicy.LENIENT)
        master = {
            "organizationId": "org-1",
            "login": {
                "username": "u",
                "password": "p",
                "uris": [{"uri": "https://example.com"}],
            },
        }
        candidate = {
            "organizationId": "org-2",
            "login": {
                "username": "u",
                "password": "p",
                "uris": [{"uri": "https://example.com"}],
            },
        }
        should_merge, reason = should_merge_items(master, candidate, config)
        assert should_merge is False
        assert reason == "conflicting_organization"


# =============================================================================
# PROPERTY-BASED TESTS
# =============================================================================

@st.composite
def login_item_strategy(draw):
    """Strategy Hypothesis valida per generare item Bitwarden sintetici."""
    username = draw(st.sampled_from(["alice@example.com", "bob@example.com", "  alice@example.com "]))
    password = draw(st.sampled_from(["Secret1!", "Secret1! ", "Other2@"]))
    uris = draw(
        st.lists(
            st.sampled_from([
                "https://example.com",
                "https://example.com/Path",
                "https://example.com/path",
                "https://other.com",
            ]),
            min_size=0,
            max_size=2,
        )
    )
    totp = draw(st.sampled_from([None, "TOTP_A", "TOTP_B"]))
    org_id = draw(st.sampled_from([None, "org-1", "org-2"]))
    notes = draw(st.sampled_from([None, "", "Note A", "Note B"]))
    dt = draw(st.sampled_from([
        "2024-01-01T10:00:00Z",
        "2024-01-01T12:00:00Z",
        "2024-01-01T10:00:00-05:00",
        None,
    ]))

    login_obj = {
        "username": username,
        "password": password,
        "uris": [{"uri": u, "match": None} for u in uris],
    }
    if totp is not None:
        login_obj["totp"] = totp

    item = {
        "type": 1,
        "id": str(draw(st.uuids())),
        "name": draw(st.text(min_size=1, max_size=20)),
        "login": login_obj,
        "revisionDate": dt,
        "creationDate": "2024-01-01T00:00:00Z",
    }
    if org_id is not None:
        item["organizationId"] = org_id
    if notes is not None:
        item["notes"] = notes
    return item


class TestPropertyBased:
    """Test basati su proprietà (Hypothesis)."""

    @settings(max_examples=50, deadline=1000)
    @given(st.text(min_size=0, max_size=100))
    def test_username_normalization_idempotent(self, text):
        """Normalizzazione username deve essere idempotente."""
        norm1 = normalize_username_min(text)
        norm2 = normalize_username_min(norm1)
        assert norm1 == norm2

    @settings(max_examples=50, deadline=1000)
    @given(st.text(min_size=0, max_size=200))
    def test_uri_normalization_idempotent(self, text):
        """Normalizzazione URI deve essere idempotente."""
        norm1 = normalize_uri_min(text)
        norm2 = normalize_uri_min(norm1)
        assert norm1 == norm2

    @settings(max_examples=25, deadline=5000)
    @given(st.lists(login_item_strategy(), min_size=0, max_size=15))
    def test_merge_idempotence(self, items):
        """
        Property: Dedup(Dedup(X)) == Dedup(X)

        Se applico la deduplica due volte allo stesso dataset,
        la seconda passata deve rimuovere 0 item.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            input_file1 = os.path.join(tmpdir, "in1.json")
            output_file1 = os.path.join(tmpdir, "out1.json")
            deleted_file1 = os.path.join(tmpdir, "del1.json")
            log_file1 = os.path.join(tmpdir, "log1.txt")

            output_file2 = os.path.join(tmpdir, "out2.json")
            deleted_file2 = os.path.join(tmpdir, "del2.json")
            log_file2 = os.path.join(tmpdir, "log2.txt")

            with open(input_file1, "w", encoding="utf-8") as f:
                json.dump({"items": items}, f)

            config = CleanerConfig(enable_dry_run=False)
            stats1 = clean_vault_advanced(
                input_file=input_file1,
                output_file=output_file1,
                deleted_file=deleted_file1,
                log_file=log_file1,
                config=config,
                log_cb=None,
            )

            stats2 = clean_vault_advanced(
                input_file=output_file1,
                output_file=output_file2,
                deleted_file=deleted_file2,
                log_file=log_file2,
                config=config,
                log_cb=None,
            )

            assert stats2.removed == 0, "Seconda passata non dovrebbe rimuovere nulla"
            assert stats1.total_end == stats2.total_end, "Numero finale di item deve essere uguale"

    @settings(max_examples=25, deadline=5000)
    @given(st.lists(login_item_strategy(), min_size=1, max_size=15))
    def test_no_information_loss_uris(self, items):
        """
        Property: No-Loss per URI

        L'unione delle URI di tutti gli item post-merge deve contenere
        tutte le URI degli item pre-merge.
        """
        uris_before = set()
        for item in items:
            for u in item["login"]["uris"]:
                uris_before.add(normalize_uri_min(u["uri"]))

        with tempfile.TemporaryDirectory() as tmpdir:
            input_file = os.path.join(tmpdir, "in.json")
            output_file = os.path.join(tmpdir, "out.json")
            deleted_file = os.path.join(tmpdir, "del.json")
            log_file = os.path.join(tmpdir, "log.txt")

            with open(input_file, "w", encoding="utf-8") as f:
                json.dump({"items": items}, f)

            config = CleanerConfig()
            clean_vault_advanced(
                input_file=input_file,
                output_file=output_file,
                deleted_file=deleted_file,
                log_file=log_file,
                config=config,
                log_cb=None,
            )

            with open(output_file, "r", encoding="utf-8") as f:
                output_data = json.load(f)

        uris_after = set()
        for item in output_data["items"]:
            if item.get("type") == 1 and item.get("login", {}).get("uris"):
                for u in item["login"]["uris"]:
                    uris_after.add(normalize_uri_min(u["uri"]))

        assert uris_before.issubset(uris_after), "Perdita di URI durante merge!"


# =============================================================================
# INTEGRATION TESTS
# =============================================================================

class TestIntegration:
    """Test di integrazione end-to-end."""

    def test_basic_deduplication(self, tmp_path):
        """Test deduplica base con dataset sintetico."""
        items = [
            {
                "type": 1,
                "id": "item1",
                "name": "Example Login 1",
                "login": {
                    "username": "user@example.com",
                    "password": "pass123",
                    "uris": [{"uri": "http://example.com"}],
                },
                "revisionDate": "2024-01-01T00:00:00Z",
            },
            {
                "type": 1,
                "id": "item2",
                "name": "Example Login 2 (duplicate)",
                "login": {
                    "username": "user@example.com",
                    "password": "pass123",
                    "uris": [{"uri": "http://example.com"}],
                },
                "revisionDate": "2024-01-02T00:00:00Z",  # Più recente
            },
            {
                "type": 1,
                "id": "item3",
                "name": "Different Login",
                "login": {
                    "username": "other@example.com",
                    "password": "different",
                    "uris": [{"uri": "http://other.com"}],
                },
                "revisionDate": "2024-01-01T00:00:00Z",
            },
        ]

        input_file = str(tmp_path / "in.json")
        output_file = str(tmp_path / "out.json")
        deleted_file = str(tmp_path / "del.json")
        log_file = str(tmp_path / "log.txt")

        with open(input_file, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        config = CleanerConfig()
        stats = clean_vault_advanced(
            input_file=input_file,
            output_file=output_file,
            deleted_file=deleted_file,
            log_file=log_file,
            config=config,
            log_cb=None,
        )

        assert stats.total_start == 3
        assert stats.total_end == 2
        assert stats.removed == 1
        assert stats.merges_count == 1

        with open(output_file, "r", encoding="utf-8") as f:
            output = json.load(f)

        assert len(output["items"]) == 2
        merged_item = [i for i in output["items"] if i["id"] == "item2"][0]
        assert merged_item["id"] == "item2"

    def test_disjoint_uris_not_merged_strict(self, tmp_path):
        """Test che URI disgiunte non vengano mergiate in modalità STRICT."""
        items = [
            {
                "type": 1,
                "id": "item1",
                "name": "Bank Login",
                "login": {
                    "username": "admin",
                    "password": "pass123",
                    "uris": [{"uri": "http://bank.com"}],
                },
                "revisionDate": "2024-01-01T00:00:00Z",
            },
            {
                "type": 1,
                "id": "item2",
                "name": "Shop Login",
                "login": {
                    "username": "admin",
                    "password": "pass123",
                    "uris": [{"uri": "http://shop.com"}],
                },
                "revisionDate": "2024-01-01T00:00:00Z",
            },
        ]

        input_file = str(tmp_path / "in.json")
        output_file = str(tmp_path / "out.json")
        deleted_file = str(tmp_path / "del.json")
        log_file = str(tmp_path / "log.txt")

        with open(input_file, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        config = CleanerConfig(merge_policy=MergePolicy.STRICT)
        stats = clean_vault_advanced(
            input_file=input_file,
            output_file=output_file,
            deleted_file=deleted_file,
            log_file=log_file,
            config=config,
            log_cb=None,
        )

        assert stats.total_end == 2
        assert stats.removed == 0
        assert stats.uri_collisions_avoided == 1


# =============================================================================
# EDGE CASES & AUDIT REGRESSION TESTS
# =============================================================================

class TestEdgeCases:
    """Test casi limite."""

    def test_empty_vault(self, tmp_path):
        """Vault vuoto non dovrebbe crashare."""
        input_file = str(tmp_path / "in.json")
        output_file = str(tmp_path / "out.json")
        deleted_file = str(tmp_path / "del.json")
        log_file = str(tmp_path / "log.txt")

        with open(input_file, "w", encoding="utf-8") as f:
            json.dump({"items": []}, f)

        config = CleanerConfig()
        stats = clean_vault_advanced(
            input_file=input_file,
            output_file=output_file,
            deleted_file=deleted_file,
            log_file=log_file,
            config=config,
            log_cb=None,
        )

        assert stats.total_start == 0
        assert stats.total_end == 0
        assert stats.removed == 0

    def test_non_login_items_preserved(self, tmp_path):
        """Item non-login devono essere preservati intatti."""
        items = [
            {"type": 2, "id": "note1", "name": "Secure Note"},
            {"type": 3, "id": "card1", "name": "Credit Card"},
        ]

        input_file = str(tmp_path / "in.json")
        output_file = str(tmp_path / "out.json")
        deleted_file = str(tmp_path / "del.json")
        log_file = str(tmp_path / "log.txt")

        with open(input_file, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        config = CleanerConfig()
        stats = clean_vault_advanced(
            input_file=input_file,
            output_file=output_file,
            deleted_file=deleted_file,
            log_file=log_file,
            config=config,
            log_cb=None,
        )

        assert stats.total_start == 2
        assert stats.total_end == 2
        assert stats.removed == 0


class TestAuditRegressions:
    """Regression tests per correttezza, zero data loss, sicurezza e idempotenza."""

    def test_password_whitespace_not_merged_by_default(self, tmp_path):
        items = [
            {
                "type": 1,
                "id": "a",
                "name": "A",
                "login": {"username": "u", "password": "secret", "uris": [{"uri": "https://ex.com"}]},
                "revisionDate": "2024-01-02T00:00:00Z",
            },
            {
                "type": 1,
                "id": "b",
                "name": "B",
                "login": {"username": "u", "password": " secret ", "uris": [{"uri": "https://ex.com"}]},
                "revisionDate": "2024-01-01T00:00:00Z",
            },
        ]
        in_p = str(tmp_path / "in.json")
        out_p = str(tmp_path / "out.json")
        del_p = str(tmp_path / "del.json")
        log_p = str(tmp_path / "log.txt")
        with open(in_p, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        stats = clean_vault_advanced(in_p, out_p, del_p, log_p, config=CleanerConfig())
        assert stats.removed == 0
        assert stats.total_end == 2

    def test_uri_path_case_preserved_in_min(self, tmp_path):
        items = [
            {
                "type": 1,
                "id": "a",
                "name": "A",
                "login": {"username": "u", "password": "p", "uris": [{"uri": "https://ex.com/App?Token=AbC"}]},
                "revisionDate": "2024-01-02T00:00:00Z",
            },
            {
                "type": 1,
                "id": "b",
                "name": "B",
                "login": {"username": "u", "password": "p", "uris": [{"uri": "https://ex.com/app?token=abc"}]},
                "revisionDate": "2024-01-01T00:00:00Z",
            },
        ]
        in_p = str(tmp_path / "in.json")
        out_p = str(tmp_path / "out.json")
        del_p = str(tmp_path / "del.json")
        log_p = str(tmp_path / "log.txt")
        with open(in_p, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        stats = clean_vault_advanced(in_p, out_p, del_p, log_p, config=CleanerConfig())
        assert stats.removed == 0
        assert stats.total_end == 2

    def test_chain_idempotence_three_items(self, tmp_path):
        items = [
            {
                "type": 1,
                "id": "A",
                "name": "A",
                "login": {"username": "u", "password": "p", "uris": [{"uri": "https://1.com"}]},
                "revisionDate": "2024-01-03T00:00:00Z",
            },
            {
                "type": 1,
                "id": "C",
                "name": "C",
                "login": {"username": "u", "password": "p", "uris": [{"uri": "https://2.com"}]},
                "revisionDate": "2024-01-02T00:00:00Z",
            },
            {
                "type": 1,
                "id": "B",
                "name": "B",
                "login": {
                    "username": "u",
                    "password": "p",
                    "uris": [{"uri": "https://1.com"}, {"uri": "https://2.com"}],
                },
                "revisionDate": "2024-01-01T00:00:00Z",
            },
        ]
        in_p = str(tmp_path / "in.json")
        out1 = str(tmp_path / "out1.json")
        del1 = str(tmp_path / "del1.json")
        log1 = str(tmp_path / "log1.txt")
        out2 = str(tmp_path / "out2.json")
        del2 = str(tmp_path / "del2.json")
        log2 = str(tmp_path / "log2.txt")
        with open(in_p, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        s1 = clean_vault_advanced(in_p, out1, del1, log1, config=CleanerConfig())
        assert s1.total_end == 1
        assert s1.removed == 2

        s2 = clean_vault_advanced(out1, out2, del2, log2, config=CleanerConfig())
        assert s2.removed == 0
        assert s2.total_end == 1

    def test_timezone_and_null_dates_determinism(self):
        items = [
            {"id": "null_dt", "revisionDate": None, "creationDate": None},
            {"id": "z_12", "revisionDate": "2024-01-01T12:00:00Z"},
            {"id": "est_10", "revisionDate": "2024-01-01T10:00:00-05:00"},  # = 15:00Z
        ]
        items.sort(key=stable_sort_key, reverse=True)
        assert items[0]["id"] == "est_10"
        assert items[1]["id"] == "z_12"
        assert items[2]["id"] == "null_dt"

    def test_rich_fields_preserved_on_merge(self, tmp_path):
        master = {
            "type": 1,
            "id": "m1",
            "name": "Master",
            "reprompt": 0,
            "organizationId": "org-1",
            "collectionIds": ["col-1"],
            "fields": [{"name": "PIN", "value": "1234", "type": 1}],
            "passwordHistory": [{"password": "old1", "lastUsedDate": "2023-01-01T00:00:00Z"}],
            "attachments": [{"id": "att1", "fileName": "a.txt"}],
            "login": {
                "username": "u",
                "password": "p",
                "passwordRevisionDate": "2023-06-01T00:00:00Z",
                "fido2Credentials": [{"credentialId": "cred1"}],
                "uris": [{"uri": "https://ex.com/app", "match": 5}],
            },
            "revisionDate": "2024-01-02T00:00:00Z",
        }
        slave = {
            "type": 1,
            "id": "s1",
            "name": "Slave",
            "favorite": True,
            "folderId": "folder-1",
            "reprompt": 1,
            "organizationId": "org-1",
            "collectionIds": ["col-1", "col-2"],
            "fields": [{"name": "Recovery", "value": "xyz", "type": 1}],
            "passwordHistory": [{"password": "old2", "lastUsedDate": "2023-02-01T00:00:00Z"}],
            "attachments": [{"id": "att2", "fileName": "b.txt"}],
            "customExtra": "keep-me",
            "login": {
                "username": "u",
                "password": "p",
                "passwordRevisionDate": "2023-09-01T00:00:00Z",
                "totp": "otpauth://totp/x?secret=JBSWY3DPEHPK3PXP",
                "fido2Credentials": [{"credentialId": "cred2"}],
                "uris": [{"uri": "https://ex.com/app", "match": 3}],
            },
            "revisionDate": "2024-01-01T00:00:00Z",
        }
        in_p = str(tmp_path / "in.json")
        out_p = str(tmp_path / "out.json")
        del_p = str(tmp_path / "del.json")
        log_p = str(tmp_path / "log.txt")
        with open(in_p, "w", encoding="utf-8") as f:
            json.dump({"items": [master, slave]}, f)

        config = CleanerConfig(preserve_all_metadata=True)
        stats = clean_vault_advanced(in_p, out_p, del_p, log_p, config=config)
        assert stats.removed == 1

        with open(out_p, "r", encoding="utf-8") as f:
            merged = json.load(f)["items"][0]

        assert merged["reprompt"] == 1
        assert merged["favorite"] is True
        assert merged["folderId"] == "folder-1"
        assert merged["customExtra"] == "keep-me"
        assert set(merged["collectionIds"]) == {"col-1", "col-2"}
        assert len(merged["fields"]) == 2
        assert len(merged["passwordHistory"]) == 2
        assert len(merged["attachments"]) == 2
        assert len(merged["login"]["fido2Credentials"]) == 2
        assert merged["login"]["passwordRevisionDate"] == "2023-09-01T00:00:00Z"
        assert merged["login"]["totp"].startswith("otpauth://")
        matches = {u.get("match") for u in merged["login"]["uris"]}
        assert {5, 3}.issubset(matches)

    def test_conflicting_totp_and_org_kept_separate_end_to_end(self, tmp_path):
        items = [
            {
                "type": 1,
                "id": "t1",
                "login": {"username": "u", "password": "p", "totp": "SECRET1", "uris": [{"uri": "https://a.com"}]},
                "revisionDate": "2024-01-02T00:00:00Z",
            },
            {
                "type": 1,
                "id": "t2",
                "login": {"username": "u", "password": "p", "totp": "SECRET2", "uris": [{"uri": "https://a.com"}]},
                "revisionDate": "2024-01-01T00:00:00Z",
            },
            {
                "type": 1,
                "id": "o1",
                "organizationId": "org-a",
                "login": {"username": "u2", "password": "p2", "uris": [{"uri": "https://b.com"}]},
                "revisionDate": "2024-01-02T00:00:00Z",
            },
            {
                "type": 1,
                "id": "o2",
                "organizationId": "org-b",
                "login": {"username": "u2", "password": "p2", "uris": [{"uri": "https://b.com"}]},
                "revisionDate": "2024-01-01T00:00:00Z",
            },
        ]
        in_p = str(tmp_path / "in.json")
        out_p = str(tmp_path / "out.json")
        del_p = str(tmp_path / "del.json")
        log_p = str(tmp_path / "log.txt")
        with open(in_p, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        stats = clean_vault_advanced(in_p, out_p, del_p, log_p, config=CleanerConfig())
        assert stats.removed == 0
        assert stats.total_end == 4

    def test_encrypted_and_malformed_vault_rejected(self, tmp_path):
        bad_payloads = [
            {"encrypted": True, "passwordProtected": True, "data": "2.abc"},
            ["not", "a", "dict"],
            {"items": "not-a-list"},
            {"items": ["not-a-dict"]},
        ]
        for idx, payload in enumerate(bad_payloads):
            in_p = str(tmp_path / f"bad_{idx}.json")
            out_p = str(tmp_path / f"out_{idx}.json")
            del_p = str(tmp_path / f"del_{idx}.json")
            log_p = str(tmp_path / f"log_{idx}.txt")
            with open(in_p, "w", encoding="utf-8") as f:
                json.dump(payload, f)

            with pytest.raises(ValueError):
                clean_vault_advanced(in_p, out_p, del_p, log_p, config=CleanerConfig())
            assert not os.path.exists(out_p)
            assert not os.path.exists(del_p)

    def test_malformed_uris_handled_safely(self, tmp_path):
        items = [
            {
                "type": 1,
                "id": "m1",
                "login": {"username": "u", "password": "p", "uris": [None, {"uri": 123}, {"uri": "https://ex.com"}]},
                "revisionDate": "2024-01-02T00:00:00Z",
            },
            {
                "type": 1,
                "id": "m2",
                "login": {"username": "u", "password": "p", "uris": "invalid-uris"},
                "revisionDate": "2024-01-01T00:00:00Z",
            },
        ]
        in_p = str(tmp_path / "in.json")
        out_p = str(tmp_path / "out.json")
        del_p = str(tmp_path / "del.json")
        log_p = str(tmp_path / "log.txt")
        with open(in_p, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        stats = clean_vault_advanced(in_p, out_p, del_p, log_p, config=CleanerConfig())
        assert stats.total_start == 2
        assert stats.total_end == 1

    def test_dry_run_writes_zero_files(self, tmp_path):
        in_p = str(tmp_path / "in.json")
        out_p = str(tmp_path / "out.json")
        del_p = str(tmp_path / "del.json")
        log_p = str(tmp_path / "log.txt")
        dec_p = str(tmp_path / "dec.json")
        with open(in_p, "w", encoding="utf-8") as f:
            json.dump({"items": []}, f)

        before = set(os.listdir(tmp_path))
        cfg = CleanerConfig(enable_dry_run=True, enable_explain=True)
        clean_vault_advanced(in_p, out_p, del_p, log_p, decision_log_file=dec_p, config=cfg)
        after = set(os.listdir(tmp_path))
        assert before == after

    def test_path_collisions_rejected_before_backup(self, tmp_path):
        in_p = str(tmp_path / "in.json")
        out_p = str(tmp_path / "out.json")
        del_p = str(tmp_path / "del.json")
        log_p = str(tmp_path / "log.txt")
        with open(in_p, "w", encoding="utf-8") as f:
            json.dump({"items": []}, f)

        for o, d in [(in_p, del_p), (out_p, in_p), (out_p, out_p)]:
            with pytest.raises(ValueError):
                clean_vault_advanced(in_p, o, d, log_p, config=CleanerConfig())
        assert [n for n in os.listdir(tmp_path) if n.endswith(".bak")] == []

    def test_log_does_not_leak_secrets_or_usernames(self, tmp_path):
        items = [
            {
                "type": 1,
                "id": "id-1",
                "name": "Secret Item Name",
                "login": {
                    "username": "sensitive_user@corp.local",
                    "password": "SuperSecretPassword!",
                    "totp": "SECRET_TOTP_SEED",
                    "uris": [{"uri": "https://corp.local"}],
                },
                "revisionDate": "2024-01-02T00:00:00Z",
            },
            {
                "type": 1,
                "id": "id-2",
                "name": "Secret Item Name",
                "login": {
                    "username": "sensitive_user@corp.local",
                    "password": "SuperSecretPassword!",
                    "uris": [{"uri": "https://corp.local"}],
                },
                "revisionDate": "2024-01-01T00:00:00Z",
            },
        ]
        in_p = str(tmp_path / "in.json")
        out_p = str(tmp_path / "out.json")
        del_p = str(tmp_path / "del.json")
        log_p = str(tmp_path / "log.txt")
        with open(in_p, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        clean_vault_advanced(in_p, out_p, del_p, log_p, config=CleanerConfig())
        with open(log_p, "r", encoding="utf-8") as f:
            log_text = f.read()

        assert "sensitive_user" not in log_text
        assert "SuperSecretPassword!" not in log_text
        assert "SECRET_TOTP_SEED" not in log_text

    def test_compact_json_and_cancellation(self, tmp_path):
        items = [
            {
                "type": 1,
                "id": "1",
                "login": {"username": "u", "password": "p", "uris": [{"uri": "https://a.com"}]},
                "revisionDate": "2024-01-02T00:00:00Z",
            },
            {
                "type": 1,
                "id": "2",
                "login": {"username": "u", "password": "p", "uris": [{"uri": "https://a.com"}]},
                "revisionDate": "2024-01-01T00:00:00Z",
            },
        ]
        in_p = str(tmp_path / "in.json")
        out_p = str(tmp_path / "out.json")
        del_p = str(tmp_path / "del.json")
        log_p = str(tmp_path / "log.txt")
        with open(in_p, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        with pytest.raises(OperationCancelledError):
            clean_vault_advanced(
                in_p,
                out_p,
                del_p,
                log_p,
                config=CleanerConfig(),
                cancel_check=lambda: True,
            )
        assert not os.path.exists(out_p)

        clean_vault_advanced(
            in_p,
            out_p,
            del_p,
            log_p,
            config=CleanerConfig(compact_json=True),
        )
        with open(out_p, "r", encoding="utf-8") as f:
            raw = f.read()
        assert "\n" not in raw
        assert json.loads(raw)["items"][0]["id"] == "1"

    def test_cli_collision_and_single_summary(self, tmp_path, capsys):
        import vw_cleaner_cli

        in_p = str(tmp_path / "in.json")
        out_p = str(tmp_path / "out.json")
        del_p = str(tmp_path / "del.json")
        log_p = str(tmp_path / "log.txt")
        with open(in_p, "w", encoding="utf-8") as f:
            json.dump({"items": []}, f)

        assert (
            vw_cleaner_cli.main(
                [in_p, "--output", out_p, "--deleted", in_p, "--quiet"]
            )
            == 1
        )
        rc = vw_cleaner_cli.main(
            [
                in_p,
                "--output",
                out_p,
                "--deleted",
                del_p,
                "--log",
                log_p,
                "--compact",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert out.count("VAULT CLEANER - SUMMARY") == 1

    def test_gui_html_escape_and_path_validation(self, tmp_path):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        QtWidgets = pytest.importorskip("PySide6.QtWidgets")
        import vw_cleaner_gui_advanced

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        win = vw_cleaner_gui_advanced.MainWindow()
        try:
            win.append_log("<b>not bold</b> & <img src=x>")
            assert "<b>not bold</b>" in win.log_view.toPlainText()

            in_p = str(tmp_path / "in.json")
            out_p = str(tmp_path / "out.json")
            with open(in_p, "w", encoding="utf-8") as f:
                json.dump({"items": []}, f)

            win.inp.setText(in_p)
            win.out.setText(out_p)
            win.del_.setText(in_p)
            ok, _ = win.validate_inputs()
            assert ok is False

            win.del_.setText(out_p)
            ok, _ = win.validate_inputs()
            assert ok is False
        finally:
            win.close()
            app.processEvents()


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
