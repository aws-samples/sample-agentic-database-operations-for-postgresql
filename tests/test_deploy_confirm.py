# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The make targets that change the account, or write an environment's settings from it,
confirm the account before they touch anything.

Pinned here:
  * `configure.py --confirm-account` resolves the account, prints account, region,
    credentials source and stack (on stderr), and proceeds only when CONFIRM_AWS_ACCOUNT
    equals the resolved account or a person types that id at a terminal; the confirmed id
    is then the only line on stdout, so a recipe can capture it;
  * a mismatch refuses naming both ids and the variable; unset with no terminal refuses
    with the command that confirms; no usable credentials refuses;
  * the set of gated targets is DERIVED from the Makefile: every recipe that reaches a
    mutating AWS command, a script that runs one, or a settings write (configure.py's
    adopt or walk), directly, through a prerequisite or through $(MAKE). Each such recipe
    runs $(CONFIRM) before its first such action, hands the confirmed id to every nested
    $(MAKE) it runs ($(CONFIRMED_ENV)), and the README lists exactly those targets;
  * behaviourally, with a fake `aws` that logs every call: a refused gate means nothing
    mutating ran (no script, no Cognito call, no Lambda invoke, no stack read before the
    gate); a confirmed recipe prints the report once and each handed-down step one line;
    credentials that move to another account mid-run are refused by the step that notices;
  * `configure.py --adopt` and the settings walk under the confirmed id write nothing from
    a stack in another account or from live settings read while the credentials resolve
    elsewhere; the config file is byte-identical after the refusal;
  * read-only targets (help, envs, check, test, lock, golden, outputs, logs) never run it.

No AWS: a fake `aws` on PATH answers sts get-caller-identity (and, when told to, a
describe-stacks for a chosen account) and logs every call.

Run:  python3 tests/test_deploy_confirm.py
"""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import pty
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ok   {label}")
    else:
        failed += 1
        print(f"  FAIL {label}")


spec = importlib.util.spec_from_file_location("configure", ROOT / "deployment/configure.py")
configure = importlib.util.module_from_spec(spec)
spec.loader.exec_module(configure)

ME = "111111111111"
OTHER = "222222222222"


@contextlib.contextmanager
def env(**kv):
    saved = {k: os.environ.get(k) for k in kv}
    for k, v in kv.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def gate(account=ME, stdin=None, **kv):
    """Run confirm_account with account_for faked; returns (rc, stdout, stderr)."""
    saved = (configure.account_for, sys.stdin)
    out, err = io.StringIO(), io.StringIO()
    try:
        configure.account_for = lambda profile: account
        if stdin is not None:
            sys.stdin = stdin
        with env(**kv), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = configure.confirm_account()
    finally:
        configure.account_for, sys.stdin = saved
    return rc, out.getvalue(), err.getvalue()


class Tty(io.StringIO):
    def isatty(self):
        return True


with tempfile.TemporaryDirectory() as tmp:
    root = pathlib.Path(tmp)
    saved_cfg = configure.CONFIG
    configure.CONFIG = root / "deploy.uat.config"
    configure.CONFIG.write_text(f"AWS_REGION = eu-west-1\nSTACK_NAME = uatp\nACCOUNT_ID = {ME}\n")
    quiet = dict(NONINTERACTIVE="1", CI=None, AWS_PROFILE="uat-admin", AWS_REGION=None, STACK_NAME=None,
                 CONFIRM_AWS_ACCOUNT_HANDED_DOWN=None)
    try:
        print("== the gate says where it would land, and hands back the confirmed id ==")
        rc, out, err = gate(CONFIRM_AWS_ACCOUNT=ME, **quiet)
        check(rc == 0, "a matching CONFIRM_AWS_ACCOUNT proceeds")
        check(out == f"{ME}\n", "stdout is the confirmed account id and nothing else")
        check(f"account      {ME}" in err and "region       eu-west-1" in err
              and "profile uat-admin" in err and "stack        uatp" in err and "environment  uat" in err,
              "the report (account, region, profile, stack, environment) goes to stderr")
        rc, out, err = gate(CONFIRM_AWS_ACCOUNT=ME, **dict(quiet, AWS_PROFILE=None, AWS_REGION="us-west-2",
                                                          STACK_NAME="from-make"))
        check(rc == 0 and "default credential chain" in err and "region       us-west-2" in err
              and "stack        from-make" in err,
              "the shell's region and the Makefile's stack name win over the file")

        print("")
        print("== a mismatch refuses, naming both ==")
        configure.CONFIG.write_text("AWS_REGION = eu-west-1\nSTACK_NAME = uatp\nACCOUNT_ID = \n")
        rc, out, err = gate(CONFIRM_AWS_ACCOUNT=OTHER, account=ME, **quiet)
        check(rc == 1 and out == "" and f"CONFIRM_AWS_ACCOUNT={OTHER}" in err and f"resolves to account {ME}" in err,
              "CONFIRM_AWS_ACCOUNT for another account: refused, both ids named, nothing on stdout")
        check(f"CONFIRM_AWS_ACCOUNT={ME}" in err, "and says what would confirm this account")
        pinned = configure.parse(configure.CONFIG.read_text().splitlines()).get("ACCOUNT_ID", "x")
        check(pinned == "", "a refused run records nothing")
        configure.CONFIG.write_text(f"AWS_REGION = eu-west-1\nSTACK_NAME = uatp\nACCOUNT_ID = {ME}\n")
        rc, out, err = gate(CONFIRM_AWS_ACCOUNT=OTHER, account=OTHER, **quiet)
        check(rc == 1 and ME in err and OTHER in err,
              "credentials for another account than the environment's: refused before the confirmation counts")

        print("")
        print("== unset and no terminal refuses with the instruction ==")
        rc, out, err = gate(CONFIRM_AWS_ACCOUNT=None, **quiet)
        check(rc == 1 and "cannot ask" in err and f"CONFIRM_AWS_ACCOUNT={ME} make <target>" in err,
              "NONINTERACTIVE=1: refused, with the command that confirms")
        rc, out, err = gate(CONFIRM_AWS_ACCOUNT=None, stdin=io.StringIO(""), **dict(quiet, NONINTERACTIVE=None))
        check(rc == 1 and "cannot ask" in err, "no terminal on stdin: refused the same way")
        rc, out, err = gate(CONFIRM_AWS_ACCOUNT="", **quiet)
        check(rc == 1 and "cannot ask" in err, "an empty CONFIRM_AWS_ACCOUNT counts as unset")

        print("")
        print("== on a terminal, the typed id is the confirmation ==")
        tty = dict(quiet, NONINTERACTIVE=None, CONFIRM_AWS_ACCOUNT=None)
        rc, out, err = gate(stdin=Tty(f"{ME}\n"), **tty)
        check(rc == 0 and "Type the account id" in err and out == f"{ME}\n", "typing the account id proceeds")
        rc, out, err = gate(stdin=Tty(f"{OTHER}\n"), **tty)
        check(rc == 1 and OTHER in err and ME in err and out == "", "typing another id refuses, naming both")
        rc, out, err = gate(stdin=Tty("\n"), **tty)
        check(rc == 1 and "Not confirmed" in err, "Enter aborts")
        rc, out, err = gate(stdin=Tty("yes\n"), **tty)
        check(rc == 1, "'yes' is not an account id")
        rc, out, err = gate(stdin=Tty(f"{ME}\n"), **dict(tty, NONINTERACTIVE="1"))
        check(rc == 1 and "cannot ask" in err, "NONINTERACTIVE=1 wins over an attached terminal")

        print("")
        print("== no usable credentials refuses ==")
        rc, out, err = gate(account="", CONFIRM_AWS_ACCOUNT=ME, **quiet)
        check(rc == 1 and "does not resolve" in err and "AWS_PROFILE" in err,
              "no account resolved: refused, saying how to point the shell at one")

        print("")
        print("== a handed-down id is checked the same way and reported in one line ==")
        rc, out, err = gate(**dict(quiet, CONFIRM_AWS_ACCOUNT=ME, CONFIRM_AWS_ACCOUNT_HANDED_DOWN="1"))
        check(rc == 0 and "🎯 Target" not in err and f"✓ account {ME} · region eu-west-1 · stack uatp" in err
              and out == f"{ME}\n",
              "handed down and matching: one line with account, region and stack, no report")
        rc, out, err = gate(account=OTHER, **dict(quiet, CONFIRM_AWS_ACCOUNT=ME, CONFIRM_AWS_ACCOUNT_HANDED_DOWN="1"))
        check(rc == 1 and ME in err and OTHER in err and "🎯 Target" in err,
              "handed down and the credentials moved: refused naming both, with the full report")
        rc, out, err = gate(CONFIRM_AWS_ACCOUNT=ME, **quiet)
        check(rc == 0 and "🎯 Target" in err and f"confirmed    CONFIRM_AWS_ACCOUNT={ME}" in err,
              "CONFIRM_AWS_ACCOUNT from the caller's own environment: the full report")

        print("")
        print("== adopt and the live defaults write nothing from another account ==")
        configure.CONFIG.write_text(f"AWS_REGION = eu-west-1\nSTACK_NAME = uatp\nACCOUNT_ID = {ME}\n"
                                    "NOTIFICATION_EMAIL = \n")
        before = configure.CONFIG.read_bytes()
        stack_answer = {"json": json.dumps({
            "StackId": f"arn:aws:cloudformation:eu-west-1:{OTHER}:stack/uatp/0f0e0d0c",
            "Parameters": [{"ParameterKey": "NotificationEmail", "ParameterValue": "ops@example.com"}]})}
        saved_aws = configure.aws
        try:
            configure.aws = lambda *a: stack_answer["json"] if "describe-stacks" in a else ""
            lines = configure.CONFIG.read_text().splitlines()
            values = configure.parse(lines)
            try:
                configure.adopt(values, lines, quiet=True, confirmed=ME)
                check(False, "adopt raises AccountDrift when the stack lives in another account")
            except configure.AccountDrift as drift:
                check(drift.confirmed == ME and drift.actual == OTHER and "uatp" in drift.what,
                      "adopt raises AccountDrift naming both ids and the stack")
            check(configure.CONFIG.read_bytes() == before, "and writes nothing")
            check(values.get("NOTIFICATION_EMAIL", "") == "", "not even in memory")
            stack_answer["json"] = stack_answer["json"].replace(f":{OTHER}:", f":{ME}:")
            adopted = configure.adopt(values, lines, quiet=True, confirmed=ME)
            check(adopted == ["NOTIFICATION_EMAIL"] and "NOTIFICATION_EMAIL = ops@example.com" in configure.CONFIG.read_text(),
                  "the same answer from the confirmed account is adopted and written")
            stack_answer["json"] = stack_answer["json"].replace('"StackId": "arn', '"StackId": "xrn')
            values["NOTIFICATION_EMAIL"] = ""
            try:
                configure.adopt(values, lines, quiet=True, confirmed=ME)
                check(False, "an answer with no readable account is refused too")
            except configure.AccountDrift as drift:
                check(drift.actual == "unknown", "an answer with no readable account is refused too")
        finally:
            configure.aws = saved_aws
        configure.CONFIG.write_bytes(before)
        lines = before.decode().splitlines()
        values = configure.parse(lines)
        holder = {"account": ME}
        saved_account_for = configure.account_for
        saved_spec = dict(configure.TEMPLATE_SETTINGS["BUDGET_LIMIT_AMOUNT"])

        def budget_from_other_account(_values):
            holder["account"] = OTHER   # the credentials move while the live value is read
            return "250"

        try:
            configure.account_for = lambda profile: holder["account"]
            for key, spec_ in configure.TEMPLATE_SETTINGS.items():
                if spec_.get("live_default") and key != "BUDGET_LIMIT_AMOUNT":
                    spec_["_saved_live"] = spec_.pop("live_default")
            configure.TEMPLATE_SETTINGS["BUDGET_LIMIT_AMOUNT"]["live_default"] = budget_from_other_account
            try:
                configure.reconcile_live_defaults(values, lines, quiet=True, confirmed=ME)
                check(False, "live defaults read while the credentials moved are refused")
            except configure.AccountDrift as drift:
                check(drift.actual == OTHER and "before writing" in drift.what,
                      "live defaults read while the credentials moved are refused before the write")
            check(configure.CONFIG.read_bytes() == before, "and the config file is byte-identical")
            holder["account"] = OTHER
            try:
                configure.reconcile_live_defaults(values, lines, quiet=True, confirmed=ME)
                check(False, "credentials already elsewhere are refused before any read")
            except configure.AccountDrift as drift:
                check("before reading" in drift.what, "credentials already elsewhere are refused before any read")
            holder["account"] = ME
            configure.TEMPLATE_SETTINGS["BUDGET_LIMIT_AMOUNT"]["live_default"] = lambda _v: "250"
            changed = configure.reconcile_live_defaults(values, lines, quiet=True, confirmed=ME)
            check(changed == ["BUDGET_LIMIT_AMOUNT"] and "BUDGET_LIMIT_AMOUNT = 250" in configure.CONFIG.read_text(),
                  "with the credentials steady on the confirmed account the live value is written")
            configure.bound_to("", "p", "before writing")
            check(True, "bound_to with no confirmed id checks nothing (a direct run outside the Makefile)")
        finally:
            configure.account_for = saved_account_for
            configure.TEMPLATE_SETTINGS["BUDGET_LIMIT_AMOUNT"] = saved_spec
            for spec_ in configure.TEMPLATE_SETTINGS.values():
                if "_saved_live" in spec_:
                    spec_["live_default"] = spec_.pop("_saved_live")
    finally:
        configure.CONFIG = saved_cfg

print("")
print("== the gated targets are derived from the recipes: everything that reaches a mutating action ==")
mk = (ROOT / "Makefile").read_text(encoding="utf-8")
recipes = {}
for m_ in re.finditer(r"^([A-Za-z][\w-]*):([^\n=]*)\n((?:\t.*\n?)*)", mk, re.M):
    name, prereqs, body = m_.group(1), m_.group(2).split(), m_.group(3)
    recipes[name] = (prereqs, body)
# A mutating AWS CLI call: creates, changes or deletes something in the account.
MUTATING_AWS = re.compile(
    r"\baws\s+(?:cloudformation\s+(?:deploy|delete-stack|create-stack|update-stack)|ecr\b|"
    r"s3\s+(?:cp|sync|rm|mb|rb)\b|s3api\s+(?:put|delete|create)|cognito-idp\s+admin-|lambda\s+invoke|"
    r"iam\s+(?:create|delete|put|attach|detach)|dynamodb\s+(?:put|delete|update)|secretsmanager\s+(?:put|create|delete))")
# configure.py invocations that write the settings file: the walk (no flag) and --adopt.
CONFIGURE_CALL = re.compile(r"configure\.py(?:\s+(--[\w-]+))?")
READ_ONLY_FLAGS = {"--verify", "--report", "--confirm", "--confirm-account", "--envs", "--choose-env", "--schema"}
SCRIPT = re.compile(r"[\w./-]+\.sh\b")


def script_path(token):
    for d in ("deployment", "deployment/destroy", "infrastructure", "tests", "tests/e2e"):
        p = ROOT / d / token
        if p.exists():
            return p
    return None


def mutating_positions(body):
    """Offsets in `body` of each mutating action: an aws call, a settings write, or a
    script whose own text runs a mutating aws call."""
    at = [m.start() for m in MUTATING_AWS.finditer(body)]
    for m in CONFIGURE_CALL.finditer(body):
        if m.group(1) not in READ_ONLY_FLAGS:
            at.append(m.start())
    for m in SCRIPT.finditer(body):
        p = script_path(os.path.basename(m.group(0)))
        if p is not None and MUTATING_AWS.search(p.read_text(encoding="utf-8", errors="replace")):
            at.append(m.start())
    return sorted(at)


SUBMAKE = re.compile(r"\$\(MAKE\)(?:\s+-[\w-]+)*\s+([\w-]+)")


def reaches(name, seen=()):
    if name in seen or name not in recipes:
        return False
    prereqs, body = recipes[name]
    if mutating_positions(body):
        return True
    return any(reaches(t, seen + (name,)) for t in prereqs + SUBMAKE.findall(body))


direct = {t for t, (_, body) in recipes.items() if mutating_positions(body)}
gated = {t for t in recipes if reaches(t)}
check(direct, f"recipes with a mutating action of their own: {sorted(direct)}")
check(gated > direct, f"plus the ones that reach one through a prerequisite or $(MAKE): {sorted(gated - direct)}")
for t in sorted(direct):
    body = recipes[t][1]
    g = body.find("$(CONFIRM)")
    check(g >= 0 and g < mutating_positions(body)[0], f"{t}: $(CONFIRM) comes before its first mutating action")
for t in sorted(gated):
    body = recipes[t][1]
    nested = [(m.start(), m.group(1)) for m in SUBMAKE.finditer(body) if m.group(1) in gated]
    for pos, sub in nested:
        check(body[max(0, pos - len("$(CONFIRMED_ENV) ")):pos] == "$(CONFIRMED_ENV) ",
              f"{t}: hands the confirmed id to $(MAKE) {sub}")
    if "$(CONFIRM)" not in body:
        callers = [c for c, (_, b) in recipes.items() if re.search(rf"\$\(MAKE\)(?:\s+-[\w-]+)*\s+{t}\b", b)]
        check(t.endswith("-run") and callers and t not in [x for p_, _ in recipes.values() for x in p_],
              f"{t}: no gate of its own, so it is an internal -run step reached only through a confirmed $(MAKE) "
              f"(callers: {callers})")
check("CONFIRM = CONFIRMED=$$($(CONFIRM_ACCOUNT)) || exit 1" in mk
      and 'CONFIRMED_ENV = CONFIRM_AWS_ACCOUNT="$$CONFIRMED" CONFIRM_AWS_ACCOUNT_HANDED_DOWN=1' in mk,
      "$(CONFIRM) captures the gate's stdout (the accepted id) and $(CONFIRMED_ENV) carries only that")
check("--confirm-account" not in mk.replace("CONFIRM_ACCOUNT = STACK_NAME='$(STACK_NAME)' "
                                              "./deployment/configure.py --confirm-account", ""),
      "the gate is reached through $(CONFIRM) only, so STACK_NAME always travels with it")
public = {t for t in gated if not t.endswith("-run")}
readme = (ROOT / "README.md").read_text(encoding="utf-8")
listed = re.search(r"The targets that confirm the account are ((?:`[\w-]+`(?:,\s+|\s+and\s+)?)+):", readme)
check(listed is not None, "the README enumerates the targets that confirm the account")
if listed:
    names = set(re.findall(r"`([\w-]+)`", listed.group(1)))
    check(names == public, f"the README's list equals the derived set less the internal -run steps "
                           f"(README: {sorted(names)}; Makefile: {sorted(public)})")
changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
check("CONFIRM_AWS_ACCOUNT" in changelog.split("## [Unreleased]", 1)[1], "CHANGELOG Unreleased names CONFIRM_AWS_ACCOUNT")
for t in ("help", "envs", "check", "test", "lock", "golden", "env-info", "outputs", "logs", "clean", "env", "smoke"):
    check(t not in gated, f"make {t} is read-only and not gated")

print("")
print("== in the Makefile, the gate comes before each step that touches the account (hermetic copy) ==")
with tempfile.TemporaryDirectory() as tmp:
    root = pathlib.Path(tmp)
    (root / "deployment" / "destroy").mkdir(parents=True)
    (root / "bin").mkdir()
    (root / "infrastructure").mkdir()
    shutil.copyfile(ROOT / "Makefile", root / "Makefile")
    shutil.copyfile(ROOT / "deploy.config.example", root / "deploy.config.example")
    shutil.copyfile(ROOT / "deployment/configure.py", root / "deployment/configure.py")
    os.chmod(root / "deployment/configure.py", 0o755)
    (root / "deploy.uat.config").write_text(f"RESOURCE_PREFIX = uatp\nAWS_REGION = eu-west-1\n"
                                            f"STACK_NAME = uatp\nACCOUNT_ID = {ME}\n"
                                            "INITIAL_ADMIN_EMAIL = a@example.com\n"
                                            f"ARTIFACTS_BUCKET = uatp-artifacts-{ME}-eu-west-1\n")
    ran = root / "ran"

    def stub(rel):
        p = root / rel
        p.write_text(f'#!/bin/sh\necho "$(basename "$0")" >> "{ran}"\n')
        os.chmod(p, 0o755)

    for rel in ("deployment/build-s3-dist.sh", "deployment/build-images.sh", "deployment/deploy-spas.sh",
                "deployment/destroy/purge-orphans.sh", "deployment/check-config.sh", "deployment/check-container.sh",
                "deployment/check-orphans.sh", "infrastructure/create-user.sh"):
        stub(rel)
    # The fake aws: every call is logged; sts get-caller-identity answers FAKE_ACCOUNT (with
    # FAKE_ACCOUNT_LATER set, only the first time, then FAKE_ACCOUNT_LATER: the credentials
    # moving to another account mid-run); with FAKE_STACK_ACCOUNT set, cloudformation
    # describe-stacks answers a deployed stack in that account carrying a notification
    # email the local config lacks; nothing else succeeds.
    aws_calls = root / "aws-calls"
    sts_calls = root / "sts-calls"
    fake_aws = root / "bin" / "aws"
    STACK_JSON = json.dumps({
        "StackId": "arn:aws:cloudformation:eu-west-1:ACCOUNT:stack/uatp/0f0e0d0c",
        "Parameters": [{"ParameterKey": "NotificationEmail", "ParameterValue": "ops@example.com"},
                       {"ParameterKey": "ResourcePrefix", "ParameterValue": "uatp"}],
    }).replace("ACCOUNT", "'\"$FAKE_STACK_ACCOUNT\"'")
    fake_aws.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{aws_calls}"\n'
        'case "$*" in\n'
        "  *sts\\ get-caller-identity*)\n"
        '    [ -n "${FAKE_ACCOUNT:-}" ] || exit 1\n'
        f'    n=$(($(cat "{sts_calls}" 2>/dev/null || echo 0) + 1)); echo "$n" > "{sts_calls}"\n'
        '    if [ -n "${FAKE_ACCOUNT_LATER:-}" ] && [ "$n" -gt 1 ]; then echo "$FAKE_ACCOUNT_LATER"; exit 0; fi\n'
        '    echo "$FAKE_ACCOUNT"; exit 0;;\n'
        "  *cloudformation\\ describe-stacks*)\n"
        '    [ -n "${FAKE_STACK_ACCOUNT:-}" ] || exit 1\n'
        f"    echo '{STACK_JSON}'; exit 0;;\n"
        "  *) exit 1;;\n"
        "esac\n")
    os.chmod(fake_aws, 0o755)
    base_env = {k: v for k, v in os.environ.items()
                if k not in ("DEPLOY_ENV", "ENV", "CONFIG_FILE", "MAKEFLAGS", "CONFIRM_AWS_ACCOUNT",
                             "CONFIRM_AWS_ACCOUNT_HANDED_DOWN", "AWS_PROFILE", "AWS_REGION", "STACK_NAME", "CI")}
    base_env["PATH"] = f"{root / 'bin'}:{base_env.get('PATH', '')}"
    base_env["NONINTERACTIVE"] = "1"
    base_env["FAKE_ACCOUNT"] = ME

    def make(*args, extra=None, env="uat", typed=None):
        """Run a make target in the hermetic copy. `typed` puts a terminal on stdin with
        that text already typed, which is how a person answers the gate's prompt."""
        for p in (ran, aws_calls, sts_calls):
            if p.exists():
                p.unlink()
        e = dict(base_env, **(extra or {}))
        cmd = ["make", "-s", "--no-print-directory", *args, f"ENV={env}"]
        if typed is None:
            r = subprocess.run(cmd, cwd=root, capture_output=True, text=True, env=e,
                               stdin=subprocess.DEVNULL, timeout=60)
        else:
            e.pop("NONINTERACTIVE", None)
            leader, follower = pty.openpty()
            try:
                os.write(leader, typed.encode())
                p = subprocess.Popen(cmd, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, env=e, stdin=follower)
                os.close(follower)
                out, err = p.communicate(timeout=60)
            finally:
                os.close(leader)
            r = subprocess.CompletedProcess(cmd, p.returncode, out, err)
        r.ran = ran.read_text().split() if ran.exists() else []
        r.aws = aws_calls.read_text().splitlines() if aws_calls.exists() else []
        r.text = r.stdout + r.stderr
        return r

    r = make("stage")
    check(r.returncode != 0 and r.ran == [] and "cannot ask" in r.stderr,
          "make stage, unconfirmed: refused, build-s3-dist.sh never ran")
    r = make("stage", extra={"CONFIRM_AWS_ACCOUNT": OTHER})
    check(r.returncode != 0 and r.ran == [] and ME in r.stderr and OTHER in r.stderr,
          "make stage, wrong id: refused naming both, nothing ran")
    r = make("stage", extra={"CONFIRM_AWS_ACCOUNT": ME})
    check(r.returncode == 0 and r.ran == ["build-s3-dist.sh"] and f"account      {ME}" in r.stderr
          and "stack        uatp" in r.stderr and "region       eu-west-1" in r.stderr,
          "make stage, confirmed: prints the target, then stages")
    check(r.stdout.strip() == "", "the confirmed id is captured by the recipe, not printed to the terminal")
    r = make("stage", extra={"CONFIRM_AWS_ACCOUNT": ME, "FAKE_ACCOUNT": ""})
    check(r.returncode != 0 and r.ran == [] and "does not resolve" in r.stderr,
          "make stage with no credentials: refused, nothing ran")
    for target, script in (("images", "build-images.sh"), ("deploy-spas", "deploy-spas.sh"),
                           ("purge-orphans", "purge-orphans.sh"), ("cognito-user", "create-user.sh")):
        r = make(target)
        check(r.returncode != 0 and r.ran == [] and not [c for c in r.aws if "sts" not in c],
              f"make {target}, unconfirmed: {script} never ran, no AWS call but STS")
        r = make(target, extra={"CONFIRM_AWS_ACCOUNT": OTHER})
        check(r.returncode != 0 and r.ran == [] and ME in r.stderr and OTHER in r.stderr,
              f"make {target}, wrong id: refused naming both, {script} never ran")
        r = make(target, extra={"CONFIRM_AWS_ACCOUNT": ME})
        check(r.returncode == 0 and r.ran == [script], f"make {target}, confirmed: {script} runs")
    r = make("deploy-stack")
    check(r.returncode != 0 and "cannot ask" in r.stderr and not [c for c in r.aws if "cloudformation" in c],
          "make deploy-stack, unconfirmed: refused, nothing adopted from the stack before the gate")
    r = make("deploy-stack", extra={"CONFIRM_AWS_ACCOUNT": ME})
    check(r.returncode != 0 and ".artifacts-env missing" in r.text
          and r.stderr.count("🎯 Target") == 1 and r.stderr.count(f"✓ account {ME}") == 1,
          "make deploy-stack, confirmed once: adopts, then its step's gate passes on the handed-down id, in one line")
    r = make("destroy")
    check(r.returncode != 0 and "cannot ask" in r.stderr and "DESTRUCTIVE" not in r.text,
          "make destroy, unconfirmed: refused before anything is described")
    r = make("deploy")
    check(r.returncode != 0 and r.ran == [] and "cannot ask" in r.stderr and not [c for c in r.aws if "sts" not in c],
          "make deploy, unconfirmed: refused before adopt or any step")
    r = make("deploy-all")
    check(r.returncode != 0 and r.ran == [] and "cannot ask" in r.stderr,
          "make deploy-all, unconfirmed: refused before any step")
    r = make("deploy-all", extra={"CONFIRM_AWS_ACCOUNT": ME})
    check(r.ran[:2] == ["build-s3-dist.sh", "build-images.sh"] and r.stderr.count("🎯 Target") == 1
          and r.stderr.count(f"✓ account {ME} · region eu-west-1 · stack uatp") == 4,
          "make deploy-all, confirmed once: the report once, then one line per step (stage, images, deploy-stack, its run)")
    r = make("deploy", extra={"CONFIRM_AWS_ACCOUNT": ME})
    check(r.ran[:2] == ["build-s3-dist.sh", "build-images.sh"] and r.stderr.count("🎯 Target") == 1
          and r.stderr.count(f"✓ account {ME}") == 4,
          "make deploy, confirmed once: the report once, then one line per step")
    r = make("test-scan", "INSTANCE_ID=db-1")
    check(r.returncode != 0 and "cannot ask" in r.stderr and not [c for c in r.aws if "lambda" in c],
          "make test-scan, unconfirmed: refused, no Lambda invoke")
    r = make("test-scan", "INSTANCE_ID=db-1", extra={"CONFIRM_AWS_ACCOUNT": OTHER})
    check(r.returncode != 0 and not [c for c in r.aws if "lambda" in c] and OTHER in r.stderr,
          "make test-scan, wrong id: refused, no Lambda invoke")
    r = make("test-scan", "INSTANCE_ID=db-1", extra={"CONFIRM_AWS_ACCOUNT": ME})
    check(any("lambda invoke" in c and '"instance_id":"db-1"' in c for c in r.aws),
          "make test-scan, confirmed: the Lambda is invoked with the instance id")
    r = make("test-scan", extra={"CONFIRM_AWS_ACCOUNT": ME})
    check(r.returncode != 0 and "INSTANCE_ID is required" in r.text and r.aws == [],
          "make test-scan without INSTANCE_ID: the usage error, before the gate resolves anything")

    print("")
    print("== preflight, check-settings and config: no settings write before the gate ==")
    uat_cfg = root / "deploy.uat.config"
    before = uat_cfg.read_bytes()
    r = make("preflight")
    check(r.returncode != 0 and "cannot ask" in r.stderr and not [c for c in r.aws if "describe-stacks" in c]
          and uat_cfg.read_bytes() == before,
          "make preflight, unconfirmed: the prerequisite checks run, then the gate refuses before the adopt")
    r = make("preflight", extra={"CONFIRM_AWS_ACCOUNT": ME})
    check(r.returncode == 0 and "Ready to deploy" in r.text and r.stderr.count("🎯 Target") == 1,
          "make preflight, confirmed: adopts and reports, one target report")
    r = make("check-settings")
    check(r.returncode != 0 and "cannot ask" in r.stderr and not [c for c in r.aws if "describe-stacks" in c],
          "make check-settings, unconfirmed: refused before the adopt")
    r = make("check-settings", extra={"CONFIRM_AWS_ACCOUNT": ME})
    check(r.returncode == 0 and any("describe-stacks" in c for c in r.aws),
          "make check-settings, confirmed: the adopt runs")
    r = make("config")
    check(r.returncode != 0 and "cannot ask" in r.stderr and r.aws == [c for c in r.aws if "sts" in c]
          and uat_cfg.read_bytes() == before,
          "make config, unconfirmed: refused at the gate, no stack read, config byte-identical")
    r = make("config", extra={"CONFIRM_AWS_ACCOUNT": OTHER})
    check(r.returncode != 0 and ME in r.stderr and OTHER in r.stderr and uat_cfg.read_bytes() == before
          and not [c for c in r.aws if "describe-stacks" in c],
          "make config, wrong id: refused naming both, no stack read, config byte-identical")

    print("")
    print("== the handed-down id is the account the gate accepted; each step re-resolves and compares ==")
    fresh_cfg = root / "deploy.fresh.config"
    r = make("deploy-all", env="fresh", typed=f"{ME}\n")
    check("Type the account id" in r.stderr and r.ran[:2] == ["build-s3-dist.sh", "build-images.sh"]
          and r.stderr.count("🎯 Target") == 1 and r.stderr.count(f"✓ account {ME}") == 4,
          "make deploy-all on a terminal: the typed id confirms every step; the report once, then one line each")
    fresh_cfg.unlink(missing_ok=True)
    r = make("deploy-all", env="fresh", typed=f"{ME}\n", extra={"FAKE_ACCOUNT_LATER": OTHER})
    check(r.returncode != 0 and "Type the account id" in r.stderr and r.ran == []
          and f"CONFIRM_AWS_ACCOUNT={ME}" in r.stderr and f"resolves to account {OTHER}" in r.stderr,
          "credentials move to another account after the typed answer: the first step refuses, naming both")
    fresh_cfg.unlink(missing_ok=True)
    r = make("deploy-stack", env="fresh", typed=f"{ME}\n", extra={"FAKE_ACCOUNT_LATER": OTHER})
    check(r.returncode != 0 and r.ran == [] and ".artifacts-env missing" not in r.text
          and f"CONFIRM_AWS_ACCOUNT={ME}" in r.stderr and f"answered from account {OTHER}" in r.stderr
          and "was not changed" in r.stderr,
          "the same for deploy-stack: the adopt under the typed id refuses the moved credentials before its step")
    fresh_cfg.unlink(missing_ok=True)

    print("")
    print("== adopting from the stack is bound to the confirmed account ==")
    uat_cfg.write_bytes(before)
    r = make("deploy-stack", extra={"CONFIRM_AWS_ACCOUNT": ME, "FAKE_STACK_ACCOUNT": OTHER})
    check(r.returncode != 0 and r.ran == [] and ".artifacts-env missing" not in r.text
          and f"CONFIRM_AWS_ACCOUNT={ME}" in r.stderr and f"answered from account {OTHER}" in r.stderr
          and "was not changed" in r.stderr,
          "a stack answer from another account: the adopt refuses, naming both ids, before the step")
    check(uat_cfg.read_bytes() == before, "and the config file is byte-identical afterwards")
    check(any("describe-stacks" in c for c in r.aws), "(the fake did answer describe-stacks with the other account's stack)")
    r = make("deploy-stack", extra={"CONFIRM_AWS_ACCOUNT": ME, "FAKE_STACK_ACCOUNT": ME})
    check(r.returncode != 0 and ".artifacts-env missing" in r.text
          and "NOTIFICATION_EMAIL = ops@example.com" in uat_cfg.read_text(),
          "a stack answer from the confirmed account: adopted, and the step runs")
    uat_cfg.write_bytes(before)
    r = make("deploy", extra={"CONFIRM_AWS_ACCOUNT": ME, "FAKE_STACK_ACCOUNT": OTHER})
    check(r.returncode != 0 and r.ran == [] and f"answered from account {OTHER}" in r.stderr
          and uat_cfg.read_bytes() == before,
          "make deploy: the same refusal before any step, config untouched")
    # The settings walk itself, under the confirmed id, on a terminal: the stack answers
    # from another account; the credentials move after the gate.
    r = make("config", typed="", extra={"CONFIRM_AWS_ACCOUNT": ME, "FAKE_STACK_ACCOUNT": OTHER})
    check(r.returncode != 0 and f"answered from account {OTHER}" in r.stderr and "was not changed" in r.stderr
          and "Resource prefix" not in r.stdout and "Saved to" not in r.stdout and uat_cfg.read_bytes() == before,
          "make config, the stack in another account: the walk refuses before its first question, config byte-identical")
    r = make("config", typed="", extra={"CONFIRM_AWS_ACCOUNT": ME, "FAKE_ACCOUNT_LATER": OTHER})
    check(r.returncode != 0 and f"answered from account {OTHER}" in r.stderr and uat_cfg.read_bytes() == before,
          "make config, credentials moved after the gate: the walk refuses, config byte-identical")
    walk = (ROOT / "deployment/configure.py").read_text(encoding="utf-8").split("def main()", 1)[1].split("if not interactive():", 1)[1]
    check("adopt(values, lines, confirmed=confirmed)" in walk
          and walk.count('bound_to(confirmed, profile, "before reading")') == 1
          and walk.count('bound_to(confirmed, profile, "before writing")') == 1
          and walk.find('"before writing"') < walk.rfind("write_back(lines, values)"),
          "the walk adopts under the confirmed id and brackets its live reads and its write")

    print("")
    print("== read-only targets never run the gate ==")
    for target in ("help", "envs", "check", "test", "lock", "golden", "env-info", "outputs", "logs"):
        r = subprocess.run(["make", "-n", target, "ENV=uat"], cwd=root, capture_output=True, text=True,
                           env=base_env, stdin=subprocess.DEVNULL, timeout=60)
        check("--confirm-account" not in r.stdout, f"make {target} does not confirm the account")

print("")
print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
