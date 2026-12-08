"""
Micro-benchmark per Bitwarden/Vaultwarden Vault Cleaner.

Verifica complessità temporale O(N) con dataset sintetici di dimensione crescente.

Usage:
    python benchmark_vw_cleaner.py

Output:
    - Tabella con tempi di esecuzione per N crescente
    - Grafico tempo vs N (se matplotlib disponibile)
    - Verifica linearità tramite regressione lineare

Author: Principal Engineer Review
Date: 2026-01-29
"""

import json
import tempfile
import os
import time
import statistics
from typing import List, Tuple
import random
import string

from vw_cleaner_core import clean_vault_advanced, CleanerConfig, MergePolicy
from vw_normalization import NormalizationLevel


# =============================================================================
# SYNTHETIC DATA GENERATION
# =============================================================================

def generate_random_string(length: int = 10, rng: random.Random | None = None) -> str:
    """Genera stringa random alfanumerica."""
    generator = rng or random
    return ''.join(generator.choices(string.ascii_letters + string.digits, k=length))


def generate_synthetic_vault(
    n_items: int,
    duplicate_ratio: float = 0.3,
    shared_uri_ratio: float = 0.5,
    seed: int = 42
) -> List[dict]:
    """
    Genera vault sintetico con caratteristiche controllate in O(N).
    
    Args:
        n_items: Numero totale di item da generare
        duplicate_ratio: Frazione di item che sono duplicati (0.0 - 1.0)
        shared_uri_ratio: Frazione di duplicati con URI condivise (0.0 - 1.0)
        seed: Random seed per riproducibilità
    
    Returns:
        Lista di item Bitwarden sintetici
    """
    rng = random.Random(seed)
    items = []
    
    n_unique = int(n_items * (1 - duplicate_ratio))
    n_duplicates = n_items - n_unique
    
    # Pool di credenziali uniche con indice O(1) verso URI originale
    unique_credentials = [
        (f"user{i}@example.com", f"pass{generate_random_string(8, rng)}")
        for i in range(n_unique)
    ]
    username_to_uri: dict[str, str] = {}
    
    # Genera item unici
    for i, (username, password) in enumerate(unique_credentials):
        uri = f"http://unique-{i}.example.com"
        username_to_uri[username] = uri
        item = {
            "type": 1,
            "id": f"unique-{i}",
            "name": f"Unique Item {i}",
            "login": {
                "username": username,
                "password": password,
                "uris": [{"uri": uri}]
            },
            "revisionDate": f"2024-01-{(i % 28) + 1:02d}T10:00:00Z",
            "creationDate": "2024-01-01T10:00:00Z",
        }
        items.append(item)
    
    # Genera duplicati (O(1) lookup)
    duplicate_sources = rng.choices(unique_credentials, k=n_duplicates) if unique_credentials else []
    
    for i, (username, password) in enumerate(duplicate_sources):
        has_shared_uri = rng.random() < shared_uri_ratio
        
        if has_shared_uri:
            uri = username_to_uri.get(username, f"http://shared-{i}.example.com")
        else:
            uri = f"http://different-{i}.example.com"
        
        item = {
            "type": 1,
            "id": f"duplicate-{i}",
            "name": f"Duplicate Item {i}",
            "login": {
                "username": username,
                "password": password,
                "uris": [{"uri": uri}]
            },
            "revisionDate": f"2024-01-{(i % 28) + 1:02d}T11:00:00Z",
            "creationDate": "2024-01-01T11:00:00Z",
        }
        items.append(item)
    
    # Shuffle per evitare pattern evidenti
    rng.shuffle(items)
    
    return items


# =============================================================================
# BENCHMARK EXECUTION
# =============================================================================

def run_single_benchmark(
    n_items: int,
    config: CleanerConfig,
    duplicate_ratio: float = 0.3,
    shared_uri_ratio: float = 0.5,
    n_runs: int = 5,
    warmup: int = 1,
) -> Tuple[float, dict]:
    """
    Esegue benchmark singolo con N item (con warmup e mediana).
    
    Args:
        n_items: Numero di item
        config: Configurazione cleaner
        duplicate_ratio: Frazione duplicati
        shared_uri_ratio: Frazione con URI condivise
        n_runs: Numero di run misurate
        warmup: Numero di run di warmup scartate
    
    Returns:
        Tupla (median_time_ms, stats_dict)
    """
    times = []
    final_stats: dict = {}
    
    for run in range(-warmup, n_runs):
        items = generate_synthetic_vault(
            n_items=n_items,
            duplicate_ratio=duplicate_ratio,
            shared_uri_ratio=shared_uri_ratio,
            seed=42 + run,
        )
        
        with tempfile.TemporaryDirectory(prefix="vw_benchmark_") as tmpdir:
            input_file = os.path.join(tmpdir, "vault.json")
            output_file = os.path.join(tmpdir, "cleaned.json")
            deleted_file = os.path.join(tmpdir, "deleted.json")
            log_file = os.path.join(tmpdir, "benchmark.log")
            
            with open(input_file, "w", encoding="utf-8") as f:
                json.dump({"items": items}, f, ensure_ascii=False)
            
            start = time.perf_counter()
            stats = clean_vault_advanced(
                input_file=input_file,
                output_file=output_file,
                deleted_file=deleted_file,
                log_file=log_file,
                config=config,
                log_cb=None,
            )
            end = time.perf_counter()
        
        if run >= 0:
            elapsed_ms = (end - start) * 1000
            times.append(elapsed_ms)
            if run == 0:
                final_stats = stats.to_dict()
    
    median_time = statistics.median(times)
    final_stats["bench_mean_ms"] = statistics.mean(times)
    final_stats["bench_stdev_ms"] = statistics.stdev(times) if len(times) > 1 else 0.0
    return median_time, final_stats


def run_benchmark_suite(
    sizes: List[int],
    config: CleanerConfig,
    duplicate_ratio: float = 0.3,
    n_runs: int = 5
) -> List[Tuple[int, float, dict]]:
    """
    Esegue suite completa di benchmark (end-to-end: include backup, I/O JSON, log).
    """
    results = []
    
    print("=" * 82)
    print("BENCHMARK SUITE (End-to-End I/O + Core) - Bitwarden/Vaultwarden Vault Cleaner")
    print("=" * 82)
    print("Configuration:")
    print(f"  Normalization:   {config.normalization_level.value}")
    print(f"  Merge policy:    {config.merge_policy.value}")
    print(f"  Compact JSON:    {config.compact_json}")
    print(f"  Duplicate ratio: {duplicate_ratio * 100}%")
    print(f"  Runs per size:   {n_runs} (with 1 warmup)")
    print("=" * 82)
    print()
    print(f"{'N Items':>10} | {'Median (ms)':>11} | {'Stdev (ms)':>10} | {'Items/sec':>11} | {'Removed':>9} | {'Groups':>8}")
    print("-" * 82)
    
    for n in sizes:
        median_time, stats = run_single_benchmark(
            n_items=n,
            config=config,
            duplicate_ratio=duplicate_ratio,
            n_runs=n_runs
        )
        
        items_per_sec = (n / median_time) * 1000 if median_time > 0 else 0
        stdev_ms = stats.get("bench_stdev_ms", 0.0)
        
        print(
            f"{n:10,} | {median_time:11.2f} | {stdev_ms:10.2f} | "
            f"{items_per_sec:11.0f} | {stats['removed']:9} | {stats['groups_analyzed']:8}"
        )
        
        results.append((n, median_time, stats))
    
    print("=" * 82)
    print()
    
    return results


def analyze_complexity(results: List[Tuple[int, float, dict]]):
    """
    Analizza complessità tramite regressione lineare.
    
    Verifica se tempo ~ O(N) calculando coefficiente di determinazione R².
    """
    if len(results) < 3:
        print("Dati insufficienti per analisi complessita")
        return
    
    # Estrai N e tempi
    ns = [r[0] for r in results]
    times = [r[1] for r in results]
    
    # Calcola regressione lineare: time = a * N + b
    n_mean = statistics.mean(ns)
    time_mean = statistics.mean(times)
    
    # Slope (a)
    numerator = sum((n - n_mean) * (t - time_mean) for n, t in zip(ns, times))
    denominator = sum((n - n_mean) ** 2 for n in ns)
    slope = numerator / denominator if denominator != 0 else 0
    
    # Intercept (b)
    intercept = time_mean - slope * n_mean
    
    # Calcola R²
    predicted_times = [slope * n + intercept for n in ns]
    ss_res = sum((t - p) ** 2 for t, p in zip(times, predicted_times))
    ss_tot = sum((t - time_mean) ** 2 for t in times)
    r_squared = 1 - (ss_res / ss_tot) if ss_tot != 0 else 0
    
    print("=" * 70)
    print("COMPLEXITY ANALYSIS")
    print("=" * 70)
    print(f"Linear regression: time = {slope:.6f} * N + {intercept:.2f}")
    print(f"R^2 (coefficient of determination): {r_squared:.4f}")
    print()
    
    if r_squared > 0.95:
        print("[OK] EXCELLENT: Strong linear relationship (R^2 > 0.95)")
        print("     Complexity is confirmed O(N)")
    elif r_squared > 0.85:
        print("[OK] GOOD: Linear relationship confirmed (R^2 > 0.85)")
        print("     Complexity is approximately O(N)")
    elif r_squared > 0.70:
        print("[WARN] MODERATE: Weak linear relationship (R^2 > 0.70)")
        print("       Complexity might have non-linear components")
    else:
        print("[FAIL] POOR: Non-linear behavior detected (R^2 < 0.70)")
        print("       Complexity analysis inconclusive")
    
    print("=" * 70)
    print()


def plot_results(results: List[Tuple[int, float, dict]]):
    """
    Crea grafico tempo vs N (richiede matplotlib).
    """
    try:
        import matplotlib.pyplot as plt
    except ImportError:
        print("[WARN] matplotlib non disponibile - skip grafico")
        return
    
    ns = [r[0] for r in results]
    times = [r[1] for r in results]
    
    plt.figure(figsize=(10, 6))
    plt.plot(ns, times, 'bo-', linewidth=2, markersize=8, label='Measured')
    
    # Fit lineare
    n_mean = statistics.mean(ns)
    time_mean = statistics.mean(times)
    numerator = sum((n - n_mean) * (t - time_mean) for n, t in zip(ns, times))
    denominator = sum((n - n_mean) ** 2 for n in ns)
    slope = numerator / denominator if denominator != 0 else 0
    intercept = time_mean - slope * n_mean
    
    fitted = [slope * n + intercept for n in ns]
    plt.plot(ns, fitted, 'r--', linewidth=2, label=f'Linear fit (y = {slope:.4f}x + {intercept:.2f})')
    
    plt.xlabel('Number of Items (N)', fontsize=12)
    plt.ylabel('Processing Time (ms)', fontsize=12)
    plt.title('Vault Cleaner Performance - Time Complexity', fontsize=14, fontweight='bold')
    plt.grid(True, alpha=0.3)
    plt.legend(fontsize=11)
    
    # Salva
    output_file = "benchmark_results.png"
    plt.savefig(output_file, dpi=150, bbox_inches='tight')
    plt.close()
    print(f"[INFO] Grafico salvato: {output_file}")
    print()


# =============================================================================
# MAIN
# =============================================================================

def main():
    """Entry point principale."""
    
    # Configurazione benchmark
    config = CleanerConfig(
        normalization_level=NormalizationLevel.MIN,
        merge_policy=MergePolicy.LENIENT,
        enable_explain=False,
        enable_dry_run=False,
    )
    
    # Dimensioni da testare (progressione esponenziale)
    sizes = [100, 500, 1000, 2000, 5000, 10000]
    
    # Esegui benchmark
    results = run_benchmark_suite(
        sizes=sizes,
        config=config,
        duplicate_ratio=0.3,  # 30% duplicati
        n_runs=3,
    )
    
    # Analisi complessità
    analyze_complexity(results)
    
    # Plot (se disponibile)
    plot_results(results)
    
    print("[OK] Benchmark completato")


if __name__ == "__main__":
    main()
