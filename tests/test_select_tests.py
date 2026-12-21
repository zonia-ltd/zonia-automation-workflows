"""Tests for scripts/select_tests.py against a small fake framework in a temp git repo."""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import select_tests  # noqa: E402

FILES = {
    "behave.ini": "[behave]\n",
    "requirements.txt": "behave==1.2.6\n",
    "README.md": "# fake\n",
    "locators.py": """\
        BUY_BUTTON = "//button[@id='buy']"
        BLOG_LINK = "//a[@id='blog']"
        MEMBERSHIP_MONTHLY_BUTTON = "//button[@id='monthly']"
        MEMBERSHIP_ANNUAL_BUTTON = "//button[@id='annual']"
    """,
    "common_variables.py": """\
        \"\"\"URLs.\"\"\"
        base_url_staging = 'https://stg/'
        detox_start_url = 'detox'
        gut_start_url = 'gut'
        blog_url = 'blog'
    """,
    "common_functions/__init__.py": "",
    "common_functions/custom_step_decorator.py": """\
        from behave import step as original_step

        def step(arg):
            def wrapper(func):
                @original_step(arg)
                def inner(*args, **kwargs):
                    func(*args, **kwargs)
                return inner
            return wrapper
    """,
    "common_functions/random_data.py": """\
        def email():
            return 'a@b.c'
    """,
    "pages/__init__.py": """\
        from .base_page import *
        from .shop_page import *
        from .blog_page import *
    """,
    "pages/base_page.py": """\
        import common_variables
        from locators import *


        class BasePage(object):
            TIMEOUT = 30

            def __init__(self, context):
                self.context = context

            def navigate(self, url):
                return common_variables.base_url_staging + url

            def click(self, locator):
                return locator
    """,
    "pages/shop_page.py": """\
        import common_variables
        import locators
        import common_functions.random_data as RD
        from pages.base_page import BasePage
        from locators import *


        class ShopPage(BasePage):
            def buy(self, product):
                self.navigate(getattr(common_variables, f"{product}_start_url"))
                self.click(BUY_BUTTON)
                return RD.email()

            def membership(self, plan):
                if plan == 'monthly':
                    name = 'MONTHLY'
                else:
                    name = 'ANNUAL'
                return getattr(locators, f"MEMBERSHIP_{name}_BUTTON")
    """,
    "pages/blog_page.py": """\
        import common_variables
        from pages.base_page import BasePage
        from locators import *


        class BlogPage(BasePage):
            def open_blog(self):
                self.navigate(common_variables.blog_url)
                return BLOG_LINK
    """,
    "features/environment.py": """\
        import common_variables


        def before_all(context):
            env_key = "base_url_staging"
            context.base = getattr(common_variables, env_key)
    """,
    "features/steps/steps.py": """\
        from common_functions.custom_step_decorator import step
        from pages import ShopPage, BlogPage


        @step('user buys "{product}"')
        def user_buys(context, product):
            ShopPage(context).buy(product.lower())


        @step('user picks "{plan}" membership')
        def user_picks_membership(context, plan):
            ShopPage(context).membership(plan)


        @step('user opens the blog')
        def user_opens_blog(context):
            BlogPage(context).open_blog()
    """,
    "features/shop.feature": """\
        Feature: Shop

          @detox @shop
          Scenario Outline: Detox funnel
            Given user buys "detox"
            Then user picks "<plan>" membership

            Examples:
              | plan    |
              | monthly |
              | annual  |

          @gut @shop
          Scenario: Gut funnel
            Given user buys "gut"
    """,
    "features/blog.feature": """\
        Feature: Blog

          @blog
          Scenario: Blog opens
            Given user opens the blog
    """,
}


def write(repo, path, content):
    p = repo / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(content))


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, msg="change"):
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    for path, content in FILES.items():
        write(tmp_path, path, content)
    commit(tmp_path, "base")
    return tmp_path


def edit(repo, path, old, new):
    p = repo / path
    text = p.read_text()
    assert old in text, (path, old)
    p.write_text(text.replace(old, new, 1))


def run(repo, base="HEAD~1", head="HEAD", tags=""):
    out = repo / "out.json"
    select_tests.main(["--framework", str(repo), "--base", base, "--head", head, "--tags", tags,
                       "--output", str(out), "--explain"])
    return json.loads(out.read_text())


DETOX_ROWS = ["features/shop.feature:10", "features/shop.feature:11"]
GUT = ["features/shop.feature:14"]
BLOG = ["features/blog.feature:4"]


def test_locator_used_by_one_page(repo):
    edit(repo, "locators.py", "id='blog'", "id='blog2'")
    commit(repo)
    r = run(repo)
    assert (r["mode"], r["locations"]) == ("subset", BLOG)


def test_dynamic_getattr_with_if_else_variable(repo):
    # membership() builds the locator name from a variable set in an if/else
    edit(repo, "locators.py", "id='annual'", "id='yearly'")
    commit(repo)
    r = run(repo)
    assert (r["mode"], r["locations"]) == ("subset", DETOX_ROWS)


def test_dynamic_getattr_fstring_pattern(repo):
    # buy() reads f"{product}_start_url": both funnels may use it, the blog doesn't
    edit(repo, "common_variables.py", "'detox'", "'detox2'")
    commit(repo)
    r = run(repo)
    assert (r["mode"], r["locations"]) == ("subset", DETOX_ROWS + GUT)


def test_unused_constant_selects_nothing(repo):
    edit(repo, "common_variables.py", "blog_url = 'blog'", "blog_url = 'blog'\nunused_url = 'x'")
    commit(repo)
    assert run(repo)["mode"] == "none"


def test_base_class_method_reaches_all_pages(repo):
    edit(repo, "pages/base_page.py", "return locator", "return str(locator)")
    commit(repo)
    r = run(repo)
    assert (r["mode"], r["locations"]) == ("subset", DETOX_ROWS + GUT)  # blog doesn't call click()


def test_base_constructor_reaches_subclasses(repo):
    edit(repo, "pages/base_page.py", "self.context = context", "self.context = context\n        self.x = 1")
    commit(repo)
    assert run(repo)["mode"] == "all"


def test_tag_filter_limits_selection(repo):
    edit(repo, "pages/base_page.py", "return locator", "return str(locator)")
    commit(repo)
    r = run(repo, tags="@detox")
    assert r["mode"] == "all"  # every scenario within @detox is affected
    assert run(repo, tags="@blog")["mode"] == "none"


def test_feature_text_change_selects_that_scenario(repo):
    edit(repo, "features/shop.feature", 'Given user buys "gut"', 'Given user buys "gut"\n    Then user picks "monthly" membership')
    commit(repo)
    r = run(repo)
    assert (r["mode"], r["locations"]) == ("subset", GUT)


def test_feature_header_change_selects_whole_file(repo):
    edit(repo, "features/shop.feature", "Feature: Shop", "Feature: Shop funnels")
    commit(repo)
    r = run(repo)
    assert (r["mode"], r["locations"]) == ("subset", DETOX_ROWS + GUT)


def test_new_feature_file_selected(repo):
    write(repo, "features/more.feature", """\
        Feature: More

          Scenario: Another blog
            Given user opens the blog
    """)
    commit(repo)
    r = run(repo)
    assert (r["mode"], r["locations"]) == ("subset", ["features/more.feature:3"])


def test_step_function_change(repo):
    edit(repo, "features/steps/steps.py", "BlogPage(context).open_blog()", "BlogPage(context).open_blog()\n    print('x')")
    commit(repo)
    r = run(repo)
    assert (r["mode"], r["locations"]) == ("subset", BLOG)


def test_helper_module_function(repo):
    edit(repo, "common_functions/random_data.py", "'a@b.c'", "'x@b.c'")
    commit(repo)
    r = run(repo)
    assert (r["mode"], r["locations"]) == ("subset", DETOX_ROWS + GUT)


def test_comment_only_change_selects_nothing(repo):
    edit(repo, "pages/shop_page.py", "class ShopPage(BasePage):", "# the shop\nclass ShopPage(BasePage):")
    commit(repo)
    assert run(repo)["mode"] == "none"


def test_ignored_paths(repo):
    write(repo, "README.md", "# changed\n")
    write(repo, ".github/workflows/x.yaml", "on: push\n")
    commit(repo)
    assert run(repo)["mode"] == "none"


def test_import_change_marks_bound_names(repo):
    edit(repo, "pages/blog_page.py", "import common_variables\n", "import common_variables\nimport json\n")
    commit(repo)
    assert run(repo)["mode"] == "none"  # nothing uses `json`


@pytest.mark.parametrize("path,old,new", [
    ("features/environment.py", "env_key", "key"),
    ("requirements.txt", "1.2.6", "1.2.7"),
    ("behave.ini", "[behave]", "[behave]\ncolor = false"),
    ("common_functions/custom_step_decorator.py", "func(*args, **kwargs)", "return func(*args, **kwargs)"),
    ("common_variables.py", "'https://stg/'", "'https://stg2/'"),  # read by before_all
    ("pages/base_page.py", "from locators import *", "from locators import *\nTIMEOUT = 5\nprint(TIMEOUT)"),
])
def test_run_all_triggers(repo, path, old, new):
    edit(repo, path, old, new)
    commit(repo)
    assert run(repo)["mode"] == "all"


def test_added_python_file_runs_all(repo):
    write(repo, "pages/new_page.py", "X = 1\n")
    commit(repo)
    assert run(repo)["mode"] == "all"


def test_undefined_step_runs_all(repo):
    edit(repo, "features/blog.feature", "Given user opens the blog", "Given user reads the blog")
    commit(repo)
    r = run(repo)
    assert r["mode"] == "all" and "no step definition" in r["reason"]


def test_missing_or_unknown_base_runs_all(repo):
    assert run(repo, base="")["mode"] == "all"
    assert run(repo, base="0" * 40)["mode"] == "all"


def test_no_changes(repo):
    assert run(repo, base="HEAD")["mode"] == "none"


def test_base_on_another_branch(repo):
    # The last tested commit doesn't have to be an ancestor: the diff compares trees.
    git(repo, "checkout", "-q", "-b", "side")
    edit(repo, "locators.py", "id='blog'", "id='side'")
    side = commit(repo)
    git(repo, "checkout", "-q", "-")
    r = run(repo, base=side)
    assert (r["mode"], r["locations"]) == ("subset", BLOG)
