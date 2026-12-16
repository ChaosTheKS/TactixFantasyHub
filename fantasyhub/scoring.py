"""Fantasy points calculators shared by the simulators and the demo data generator."""
import numpy as np


def football_points(sc, typ, minutes, goals, assists, clean_sheet, conceded=0, other=0.0):
    """Points for one football appearance (scalar or numpy arrays)."""
    played = np.asarray(minutes) > 0
    long = np.asarray(minutes) >= 60
    pts = played * sc["appearance"] + long * sc["appearance_60"]
    pts = pts + np.asarray(goals) * sc["goal"].get(typ, 0)
    pts = pts + np.asarray(assists) * sc["assist"]
    pts = pts + long * np.asarray(clean_sheet) * sc["clean_sheet"].get(typ, 0)
    pts = pts + long * (np.asarray(conceded) // 2) * sc["conceded_per_2"].get(typ, 0)
    pts = pts + played * np.asarray(other)
    return pts


def _table_lookup(table, pos):
    """pos is an int array of 1-based positions; positions past the table score 0."""
    arr = np.concatenate([np.asarray(table, dtype=float), np.zeros(64)])
    idx = np.clip(np.asarray(pos) - 1, 0, len(arr) - 1)
    return arr[idx]


def f1_driver_points(sc, qual_pos, finish_pos, dnf, fastest_lap):
    """Vectorised F1 driver points. All inputs are arrays of equal shape."""
    qual = _table_lookup(sc["qualifying"], qual_pos)
    race = _table_lookup(sc["race"], finish_pos)
    gained = np.asarray(qual_pos) - np.asarray(finish_pos)
    move = np.where(gained > 0, gained * sc["position_gained"], gained * abs(sc["position_lost"]))
    classified = qual + race + move + np.asarray(fastest_lap) * sc["fastest_lap"]
    return np.where(np.asarray(dnf), qual + sc["dnf"], classified)
