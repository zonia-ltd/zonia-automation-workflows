# zonia-automation-workflows

## Running only the affected tests

`Nightly Restore Detox` has a `selection` input. With `changed`, it runs only the
scenarios that framework changes since the last successful run can affect:

1. Each successful run saves the framework commit it tested in the Actions
   cache, one entry per env and tag set. The SHA is stored inside the cache, not
   in its key, since anyone can list a public repo's cache keys. GitHub evicts
   caches unused for 7 days, so after a quiet week the next run runs everything.
2. The next `changed` run diffs the framework against that commit (or against
   `base_ref`, if given) and runs `scripts/select_tests.py`. The script maps
   changed lines to the functions, page methods, locators and URL constants they
   belong to, follows what uses them up to the step definitions, and picks the
   scenarios whose steps are affected.
3. It runs **everything** whenever it can't be sure: no stored commit, a change
   to `features/environment.py`, `requirements.txt`, `behave.ini` or `data/`,
   code reachable from the environment hooks, module-level code other than
   constants and imports, added or removed `.py` files, or a step it can't match.
   If nothing within the tags is affected, behave doesn't run and the job passes.

The run summary lists the selected scenarios and why each was picked. To try it
locally against a framework checkout:

```sh
pip install behave==1.2.6
python scripts/select_tests.py --framework ../automation-testing-framework \
  --base <old-sha> --head HEAD --tags @restore_detox --explain
```

Lookups the code builds at runtime, like `getattr(common_variables, f"{context.funnel}_start_url")`,
count as using every constant whose name fits the pattern, so the selector can
pick more scenarios than strictly needed, but it shouldn't miss one.
Tests: `pip install behave==1.2.6 pytest && python -m pytest tests`.
