"""Offline database copy and restore for the Workstead host operator."""
import argparse
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import store


def readonly(path):
    if not path.is_file() or path.is_symlink():
        raise ValueError(f'Missing or invalid database: {path.name}')
    return closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=10))


def verify(db, name):
    if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise ValueError(f'SQLite integrity check failed for {name}.')
    if db.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError(f'Foreign key check failed for {name}.')


def copy_data(source, destination, restore=False):
    """Copy each SQLite database to a new path. Stop Workstead before running."""
    source = Path(source).resolve()
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink() or destination.resolve().is_relative_to(source):
        raise ValueError('Choose a new destination outside the source data directory.')
    with readonly(source / 'accounts.sqlite3') as registry:
        business_ids = [store.key(row[0]) for row in registry.execute('SELECT DISTINCT business_id FROM users')]
    names = ['accounts.sqlite3', *(identifier + '.sqlite3' for identifier in business_ids)]
    with tempfile.TemporaryDirectory(prefix='.workstead-copy-', dir=destination.parent) as stage:
        directory = Path(stage) / 'databases'
        directory.mkdir(mode=0o700)
        for name in names:
            target = directory / name
            descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
            with readonly(source / name) as live, closing(sqlite3.connect(target)) as saved:
                live.backup(saved)
                if restore and name == 'accounts.sqlite3':
                    saved.execute('DELETE FROM sessions')
                    saved.commit()
                verify(saved, name)
        directory.rename(destination)
    return len(names)


def main():
    parser = argparse.ArgumentParser(description='Copy a stopped Workstead database to a new private directory.')
    parser.add_argument('operation', choices=('backup', 'restore'))
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        count = copy_data(args.source, args.destination, restore=args.operation == 'restore')
    except (OSError, ValueError, sqlite3.Error) as error:
        raise SystemExit(str(error))
    print(f'Verified {count} databases in {args.destination}.')


if __name__ == '__main__':
    main()
