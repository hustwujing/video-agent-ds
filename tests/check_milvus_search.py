"""Standalone BM25, alias-switch and delete smoke using the SQL-owned build lifecycle."""

from run_material_incremental_check import main


if __name__ == '__main__':
    main(['test_full_snapshot_position_switch_then_catch_up_and_release_old'])
