"""Select the benchmark suites of a finished pipeline from its collected job archives."""

import fnmatch
import json
import os
from pathlib import Path
import re
import sys
import zipfile

# The selected commit decides the number of written suites, each one starts a job.
WRITTEN_LIMIT = 100


def select(suites, statuses, artifacts):
    """Return the suites to compare and the notes for the run summary.

    Named suites need the archive of a successful job.
    Rules, the suites with a match, take their suites from the files
    hpc-benchmarks/<suite name>.json of these archives, only the member names are read.
    The files hpc-benchmarks/<suite name>/<part>.json of several archives form one suite,
    for example the points of a scaling series measured by separate jobs.
    """
    rules = [suite for suite in suites if 'match' in suite]
    named = [suite for suite in suites if 'match' not in suite]
    selected, notes = [], []
    for suite in named:
        status = statuses.get(suite.get('archive'))
        if status == 'success':
            selected.append(suite)
        elif status is None:
            notes.append(f'Benchmark suite {suite.get("name")} skipped, this run collected no archive {suite.get("archive")}.')
        else:
            notes.append(f'Benchmark suite {suite.get("name")} skipped, the job of archive {suite.get("archive")} finished with {status}.')
    if not rules:
        return selected, notes
    names = {suite.get('name') for suite in named}
    found, matches = {}, {}
    searched = 0
    for archive, status in sorted(statuses.items()):
        path = Path(artifacts) / archive
        if status != 'success' or not path.is_file():
            continue
        searched += 1
        with zipfile.ZipFile(path) as source:
            members = source.namelist()
        for member in members:
            written = re.fullmatch(r'hpc-benchmarks/([^/]+)\.json', member)
            part = re.fullmatch(r'hpc-benchmarks/([^/]+)/([^/]+)\.json', member)
            if not written and not part:
                continue
            name = (written or part)[1]
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_. -]{0,100}', name):
                raise ValueError(f'The archive {archive} holds the invalid suite name {name!r}.')
            if part and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.=+ -]{0,100}', part[2]):
                raise ValueError(f'The archive {archive} holds the invalid part name {part[2]!r} of suite {name}.')
            suite = found.get(name)
            # Only parts of the same suite may share a name, a file or a named suite is defined once.
            if name in names and not (part and suite and 'parts' in suite):
                raise ValueError(f'Benchmark suite {name} is defined more than once, last in archive {archive}.')
            if suite is None:
                names.add(name)
                rule = next((rule for rule in rules if fnmatch.fnmatchcase(name, rule['match'])), None)
                if rule is None:
                    raise ValueError(f'No suite rule matches the benchmark suite {name} of archive {archive}.')
                if part and not rule.get('tool', 'customSmallerIsBetter').startswith('custom'):
                    raise ValueError(f'Benchmark suite {name} consists of parts, which need a custom tool.')
                suite = found[name] = {key: value for key, value in rule.items() if key != 'match'} | (
                    {'name': name, 'parts': []} if part else {'name': name, 'archive': archive, 'file': member})
                matches[name] = rule['match']
                if written:
                    notes.append(f'Benchmark suite {name} found in archive {archive}, rule {rule["match"]}.')
            if part:
                if any(entry['file'] == member for entry in suite['parts']):
                    raise ValueError(f'Part {part[2]} of benchmark suite {name} is written more than once, '
                                     f'last in archive {archive}.')
                suite['parts'].append({'archive': archive, 'file': member})
    for name, suite in sorted(found.items()):
        if 'parts' in suite:
            suite['parts'].sort(key=lambda entry: entry['file'])
            archives = len({entry['archive'] for entry in suite['parts']})
            notes.append(f'Benchmark suite {name} found as {len(suite["parts"])} parts in {archives} archives, '
                         f'rule {matches[name]}.')
    if len(found) > WRITTEN_LIMIT:
        raise ValueError(f'The jobs wrote {len(found)} benchmark suites, at most {WRITTEN_LIMIT} are supported.')
    notes.append(f'Found {len(found)} written benchmark suites in {searched} archives of successful jobs.')
    return selected + [found[name] for name in sorted(found)], notes


def main():
    suites = json.loads(os.environ['SUITES'])
    statuses = json.loads(Path(os.environ['STATUS_FILE']).read_text())
    try:
        selected, notes = select(suites, statuses, os.environ['ARTIFACTS'])
    except ValueError as error:
        print(f'::error::{error}')
        sys.exit(1)
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as summary:
        summary.write(''.join(f'{note}\n' for note in notes))
    for suite in selected:
        if 'parts' in suite:
            print(f'Benchmark suite {suite["name"]} selected, {len(suite["parts"])} parts.')
        else:
            print(f'Benchmark suite {suite.get("name")} selected, file {suite.get("file")} of archive {suite.get("archive")}.')
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        output.write(f'suites={json.dumps(selected, separators=(",", ":"))}\n')


if __name__ == '__main__':
    main()
