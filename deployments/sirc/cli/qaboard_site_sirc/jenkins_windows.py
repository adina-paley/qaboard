r"""
The `windows` runner: each run of `qa batch --runner windows` is a build of a Jenkins job that runs a PowerShell
script on a Windows host. A runner of SIRC's site package, registered with the `qaboard.runners` entry point.
Users' docs: website/docs/jenkins-integration.mdx. Other SIRC code imports trigger_run, poll_jenkins_status...

qaboard.yaml:
```yaml
runners:
  default: local       # the runner is named windows: qa batch --runner windows my-batch
  jenkins:
    build_url: http://jenkins.example.com/job/WindowsExecutor
    token: "1234"
```
The Jenkins job: "Trigger builds remotely" with that token, a String parameter **task** (the .bat to run), and a
step "Execute Windows Batch command":
```
rem mount the shares your runs read and write, e.g.
net use \\fileserver\inputs
@echo "%task%"
"%task%"
```

The runs' commands are POSIX command lines, as all runners get them (values quoted with shlex.quote): the script
runs their words as PowerShell values (powershell_line), never as code.
"""
import math
import os
import re
import time
from typing import Any
from collections.abc import Iterable

from qaboard import ui
from qaboard.http_client import LOG_HOOKS
from qaboard.runners.base import BaseRunner
from qaboard.runners.job import Job
from qaboard.run import RunContext
from qaboard.checks import Check
from qaboard.compat import linux_to_windows, linux_to_windows_path
from qaboard.config import config

from qaboard.api import api_prefix, api_verify, api_timeout, headers as api_headers, project_name
from qaboard.credentials import check_destination


# PowerShell reads these as single quotes, like ' (also ‘ ’ ‚ ‛): in a single-quoted string, each is doubled
PS_SINGLE_QUOTES = "'\u2018\u2019\u201a\u201b"


def ps_literal(value: Any) -> str:
  """A PowerShell single-quoted string with the value: PowerShell reads it as a value, never as code."""
  text = str(value)
  for quote in PS_SINGLE_QUOTES:
    text = text.replace(quote, quote * 2)
  return f"'{text}'"


def native_arg(arg: str) -> str:
  """
  An argument for a program (qa.exe, python.exe), quoted as programs read their command line (CommandLineToArgvW).
  Windows PowerShell 5.1 passes arguments to programs without escaping their double quotes, adds double quotes around
  those with spaces, and drops empty ones ("legacy" passing: the script asks PowerShell 7 for the same). It passes those
  we quote as they are: then a value stays one argument.
  """
  import subprocess
  return subprocess.list2cmdline([arg])


class CommandError(ValueError):
  """A command line the windows runner doesn't turn into PowerShell"""


def split_command(command: str) -> list[tuple[str, list[str]]]:
  """
  The commands of a POSIX command line, as `qa batch` gives runners (values quoted with shlex.quote), each with the
  operator before it ('' for the first, '&&' or ';'): words, in single or double quotes. Backslashes stay as they are,
  like in Windows paths. What the shell would run as code (unquoted $, `, |, &, <, >, (, ), or $ and ` in double
  quotes) raises CommandError: the runner doesn't guess which shell it was written for.
  """
  commands: list[tuple[str, list[str]]] = []
  words: list[str] = []
  word: list[str] | None = None  # None: between words
  operator = ''
  i, n = 0, len(command)

  def end_word():
    nonlocal word
    if word is not None:
      words.append(''.join(word))
      word = None

  def end_command(next_operator: str):
    nonlocal words, operator
    end_word()
    if not words:
      raise CommandError(f"a command is missing before or after {next_operator or 'the end'}")
    commands.append((operator, words))
    words, operator = [], next_operator

  while i < n:
    c = command[i]
    if c.isspace():
      end_word()
      i += 1
    elif c == "'":
      end = command.find("'", i + 1)
      if end < 0:
        raise CommandError("a single quote isn't closed")
      word = [*(word or []), command[i + 1:end]]
      i = end + 1
    elif c == '"':
      text, i = [], i + 1
      while i < n and command[i] != '"':
        if command[i] == '\\' and i + 1 < n and command[i + 1] in '"\\':
          i += 1
        elif command[i] in '$`':
          raise CommandError(f"{command[i]} in double quotes is a shell expansion: put the value in single quotes")
        text.append(command[i])
        i += 1
      if i >= n:
        raise CommandError("a double quote isn't closed")
      word = [*(word or []), ''.join(text)]
      i += 1
    elif command.startswith('&&', i):
      end_command('&&')
      i += 2
    elif c == ';':
      end_command(';')
      i += 1
    elif c in '|&<>()$`':
      raise CommandError(f"{c} outside quotes is shell code: only commands joined by && or ; are supported")
    else:
      word = [*(word or []), c]
      i += 1
  end_command('')
  return commands


def ps_command(argv: list[str]) -> str:
  """One command, its words as values"""
  name, *args = argv
  if name.lower() in ('cd', 'chdir', 'set-location') and len(args) == 1:
    # -LiteralPath: [ and ] in folder names aren't wildcards
    return f"Set-Location -LiteralPath {ps_literal(args[0])}"
  return ' '.join(['&', ps_literal(name), *(ps_literal(native_arg(arg)) for arg in args)])


def powershell_line(command: str | list[str]) -> str:
  """
  The PowerShell for a command line as `qa batch` gives runners, or for a list of arguments. Words become
  single-quoted values, `a && b` becomes `a; if ($?) { b }` (Windows PowerShell 5.1 has no &&).
  """
  commands = [('', list(command))] if isinstance(command, (list, tuple)) else split_command(command)
  line = ''
  closing = ''
  for operator, argv in commands:
    if operator == '&&':
      line += '; if ($?) { '
      closing += ' }'
    elif operator == ';':
      line += closing + '; '
      closing = ''
    line += ps_command(argv)
  return line + closing


def bat_value(value: Any) -> str:
  """A path in a .bat file, in double quotes: % is doubled, a double quote can't be in it"""
  text = str(value)
  if '"' in text:
    raise CommandError(f"a path with a double quote can't be in a .bat file: {text}")
  return text.replace('%', '%%')



# Valid values for PowerShell's $ErrorActionPreference (case-insensitive)
ERROR_ACTION_PREFERENCES = frozenset({"continue", "stop", "silentlycontinue", "inquire", "ignore"})
DEFAULT_ERROR_ACTION = "Stop"


def get_error_action(job_options: dict[str, Any] | None) -> str:
  # ErrorActionPreference can be configured per-job, with an env var, and defaults to "Stop"
  preference = (job_options or {}).get('error_action') or os.environ.get('QA_RUNNER_ERROR_ACTION') or DEFAULT_ERROR_ACTION
  if preference.lower() not in ERROR_ACTION_PREFERENCES:
    ui.warning(f"Invalid ErrorActionPreference: {preference}: using {DEFAULT_ERROR_ACTION}.", hint=f"Use one of: {', '.join(sorted(ERROR_ACTION_PREFERENCES))}")
    preference = DEFAULT_ERROR_ACTION
  return preference


# Defaults for polling Jenkins builds
DEFAULT_POLL_TIMEOUT_SECONDS = 2 * 60 * 60  # 2 hours
DEFAULT_POLL_INTERVAL_SECONDS = 30          # 0.5 minute
# Statuses while a Jenkins build is not finished yet
ACTIVE_BUILD_STATUSES = frozenset({"BLOCKED", "STUCK", "running"})

def build_powershell_env(context_env: dict[str, Any]) -> list[str]:
  """Render custom node env vars as `$Env:KEY = 'value'` lines (values are PowerShell values: ps_literal).
  A `prepend_path` key is special: instead of setting a variable, it prepends to the existing PATH."""
  env_lines = []
  env = dict(context_env)

  # $PATH-like: prepend dirs to the existing PATH instead of overwriting it
  prepend_path = env.pop('prepend_path', None)
  if prepend_path:
    if isinstance(prepend_path, str):
      prepend_path = [prepend_path]

    # PowerShell single-quoted strings are literal: $env:PATH is concatenated at runtime, not interpolated
    joined = ';'.join(str(path) for path in prepend_path)
    env_lines.append(f"$Env:PATH = {ps_literal(joined + ';')} + $env:PATH")
    
    # a regular PATH key would overwrite the prepended value since it's rendered after
    if 'PATH' in env:
      ui.warning("The custom PATH is ignored: prepend_path takes precedence.")
      del env['PATH']

  for key, value in env.items():
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', str(key)):
      raise CommandError(f"Not an environment variable's name: {key!r}")
    env_lines.append(f"$Env:{key} = {ps_literal(value)}")
  return env_lines


def resolve_poll_settings(timeout_seconds: float | None = None, interval_seconds: float | None = None) -> tuple[int, int]:
  """Resolve the polling timeout and interval: explicit params > environment variables > defaults."""
  def resolve(val: Any, env_var: str, default: int, param_name: str) -> int:
    # fallback to defaults
    if val is None and env_var not in os.environ:
      return default

    # resolve value according to the precedence ladder
    raw: Any = val if val is not None else os.environ.get(env_var)
    try:
      result = int(float(raw))
      if result <= 0:
        raise ValueError
    except (TypeError, ValueError, OverflowError):
      source = env_var if val is None else param_name
      ui.warning(f"Invalid value for {source}: {raw}: using the default ({default} seconds).", hint="Use a positive number of seconds")
      return default
    return result

  return (resolve(timeout_seconds, 'QA_JENKINS_TIMEOUT', DEFAULT_POLL_TIMEOUT_SECONDS, 'timeout_seconds'),
          resolve(interval_seconds, 'QA_JENKINS_STATUS_INTERVAL', DEFAULT_POLL_INTERVAL_SECONDS, 'interval_seconds'))


def get_jenkins_config():
    jenkins_config = {}
    error = None
    if "QA_RUNNERS_JENKINS_BUILD_URL" in os.environ:
        jenkins_config["build_url"] = os.environ["QA_RUNNERS_JENKINS_BUILD_URL"]
    if "QA_RUNNERS_JENKINS_TOKEN" in os.environ:
        jenkins_config["token"] = os.environ["QA_RUNNERS_JENKINS_TOKEN"]
    if not jenkins_config:
        if 'runners' not in config or 'jenkins' not in config['runners']:
            error = "You must configure your Jenkins runner in qaboard.yaml"
        jenkins_config.update(config['runners']['jenkins'])
    if "build_url" not in jenkins_config:
          error = "You must configure your Jenkins runner in qaboard.yaml with build_url (and usually a token)"
    if error:
        ui.error(error, hint="See https://samsung.github.io/qaboard/docs/jenkins-integration")
        raise ValueError(error)
    return jenkins_config


def _answer(r) -> str:
    """What the server answered, in one line"""
    try:
        body = r.json()
        return str(body.get('error') or body) if isinstance(body, dict) else str(body)
    except Exception:
        return (r.text or '').strip()[:500] or r.reason or ''


def trigger_run(task: str) -> dict:
    import requests
    from qaboard.config import commit_id
    jenkins_config = get_jenkins_config()
    data = {
        "build_url": jenkins_config["build_url"],
        "token": jenkins_config.get("token"),
        "cause": "Triggered by QA-Board",
        "params": {
            "task": task,
        },
        # Without a token (QABOARD_TOKEN, `qa auth login`), the server only starts the jobs of the project's qaboard.yaml
        "project": project_name(),
        "commit": commit_id,
    }
    check_destination(api_prefix)
    r = requests.post(f"{api_prefix}/jenkins/build/trigger/", json=data, headers=api_headers, verify=api_verify, timeout=api_timeout, hooks=LOG_HOOKS)
    try:
        r.raise_for_status()
        if r.json().get('error'):
            raise ValueError
    except Exception:
        ui.fail(f"Could not start the Jenkins job running on Windows {task} (HTTP {r.status_code}): {_answer(r)}", details=str(r.headers))
    job_url = f"{r.json()['web_url']}console" if 'web_url' in r.json() else r.json()['url']
    ui.echo(f"A Jenkins job is now running on Windows. Its status (and errors): {job_url}", fg='blue')
    return r.json()




def build_status(build_info):
  import requests
  from requests.adapters import HTTPAdapter, Retry

  # Adding callback function on each retry attempt using requests/urllib3
  # https://stackoverflow.com/questions/51188661/adding-callback-function-on-each-retry-attempt-using-requests-urllib3
  class CallbackRetry(Retry):
      def __init__(self, *args, **kwargs):
          self._callback = kwargs.pop('callback', None)
          super().__init__(*args, **kwargs)
      def new(self, **kw):
          kw['callback'] = self._callback
          return super().new(**kw)
      def increment(self, method, url, *args, **kwargs):  # ty: ignore[incompatible-method-override]: urllib3 calls it so
          if self._callback:
            self._callback(url)
          return super().increment(method, url, *args, **kwargs)



  session = requests.Session()
  session.hooks['response'].append(LOG_HOOKS['response'])
  adapter = HTTPAdapter(
    # https://urllib3.readthedocs.io/en/latest/reference/urllib3.util.html#urllib3.util.Retry.
    max_retries=CallbackRetry(
      connect=5, read=5, status=5, total=10,
      status_forcelist=[500, 502, 503, 504],
      backoff_factor=1,
      # by default won't retry non-idempotent requests like POST
      # but it's not an issue for us, we retry everything
      allowed_methods=None,
      callback=lambda url: ui.echo(f'Retrying {url}', fg='yellow', dim=True),
    )
  )
  session.mount('https://', adapter)
  session.mount('http://', adapter)
  from qaboard.config import commit_id
  check_destination(api_prefix)
  # the project and commit whose Jenkins jobs it checks: a batch's token only checks theirs
  body = {**build_info, "project": project_name(), "commit": commit_id}
  r = session.post(f"{api_prefix}/jenkins/build/", json=body, headers=api_headers, verify=api_verify, timeout=api_timeout, hooks=LOG_HOOKS)
  try:
      r.raise_for_status()
      if r.json().get('error'):
          raise ValueError
  except Exception:
      ui.fail(f"Could not get the status of the Jenkins job (HTTP {r.status_code}): {_answer(r)}", details=str(r.headers))
  return r.json()['status']


def _poll_jenkins_status(build_info: dict[str, Any], timeout_seconds: float | None = None, interval_seconds: float | None = None) -> str:
  """Wait for a Jenkins build to finish, and return its final status.
  Timeout / interval defaults to 2h / 30s, overridable with env vars, and explicit parameters take precedence."""
  timeout, interval = resolve_poll_settings(timeout_seconds, interval_seconds)
  max_tries = math.ceil(timeout / interval)

  status = build_status(build_info)
  tries = 0
  while status in ACTIVE_BUILD_STATUSES and tries < max_tries:
    ui.echo(f"status: {status}", dim=True)
    time.sleep(interval)
    status = build_status(build_info)
    tries += 1
  ui.echo(f"Jenkins job finished with status: {status}")
  return status


def poll_jenkins_status(build_info: dict[str, Any], timeout_seconds: float | None = None, interval_seconds: float | None = None) -> bool:
  """Wait for a Jenkins build to finish. Returns whether its final status is 'success'.
  You must pass `build_info`, which is returned by `JenkinsWindowsRunner.start()`, so we can identify your jenkins job."""
  return _poll_jenkins_status(build_info, timeout_seconds, interval_seconds) == 'success'


def wait_for_build(build_info, should_print_log=True):
  status = _poll_jenkins_status(build_info)
  if should_print_log:
    log_url = f"{build_info['web_url']}consoleText" if 'web_url' in build_info else build_info['url']
    print_log(log_url)
  if status != 'success':
    ui.error(f'The Jenkins job ended with status {status}: {build_info["web_url"] if "web_url" in build_info else build_info["url"]}')
    raise Exception(f"The Jenkins job ended with status {status}")


def print_log(log_url):
    import requests
    try:
        r = requests.get(log_url, timeout=api_timeout, hooks=LOG_HOOKS)
        result = r.text
        ui.echo("JENKINS LOG:", fg='blue', bold=True)
        print(result)
    except Exception as e:
        ui.warning(f"Could not get the Jenkins job's log from {log_url}: {ui.request_problem(e)}")


class JenkinsWindowsRunner(BaseRunner):
  type = "windows"
  platform = "windows"
  # its settings are under runners.jenkins in qaboard.yaml (qa doctor)
  settings_key = "jenkins"

  def __init__(self, run_context : RunContext):
    self.run_context = run_context


  def start(self, blocking=True, log_path=None, should_print_log=True) -> dict:
    # To allow the jenkins job to write we need permissions to be wide open
    self.run_context.output_dir.mkdir(exist_ok=True, parents=True)
    try: # can't be done reliably at SIRC
      self.run_context.output_dir.chmod(0o777)
    except Exception:
      pass

    # Can't use commands with more than 256 characters, so we use a script to save space
    command = self.run_context.command
    assert command

    # external callers may pass a duck-typed context without those attributes
    job_options = getattr(self.run_context, 'job_options', None)
    context_env = getattr(self.run_context, 'env', None) or {}
    # their own PowerShell code, run as it is: never values from users
    powershell = getattr(self.run_context, 'powershell', None)

    if not log_path:
      log_path = self.run_context.output_dir / 'log.txt'

    try:
      line = powershell or powershell_line(command)
    except CommandError as e:
      raise CommandError(f"The windows runner can't run {command!r}: {e}. Your own PowerShell code goes in the run context's `powershell`.") from None

    from qaboard.config import user
    script = "\n".join([
      # TODO: use this? job_options.get('user', user)
      f"Set-Location -LiteralPath {ps_literal(linux_to_windows(os.getcwd()))}",
      f"$Env:QA_USER = {ps_literal(user)}",
      *build_powershell_env(context_env),
      # https://stackoverflow.com/questions/40098771/changing-powershells-default-output-encoding-to-utf-8
      "$PSDefaultParameterValues['Out-File:Encoding'] = 'utf8'",
      # PowerShell 7 passes the programs' arguments like Windows PowerShell 5.1 (native_arg)
      "$PSNativeCommandArgumentPassing = 'Legacy'",
      f"$ErrorActionPreference = \"{get_error_action(job_options)}\"",
      # https://stackoverflow.com/questions/50912801/output-multiple-command-results-to-a-single-txt-file
      f"& {{ {line} }} | Tee-Object -LiteralPath {ps_literal(linux_to_windows_path(log_path))}",
      'exit $lastExitCode',
    ])
    script_path = self.run_context.output_dir / 'run.ps1'
    with script_path.open('w', newline='\r\n') as f:
      f.write(script)
    bat_script_path = (self.run_context.output_dir / 'run.bat').resolve()
    with bat_script_path.open('w', newline='\r\n') as f:
      # -File: the path is a path (Windows PowerShell reads its first argument as code: -Command)
      f.write(f'powershell -ExecutionPolicy Bypass -File "{bat_value(linux_to_windows_path(script_path))}"')
    build_info = trigger_run(task=f'{linux_to_windows_path(bat_script_path)}')
    ui.echo(f"Jenkins: {build_info}", dim=True)

    if blocking:
      wait_for_build(build_info, should_print_log)

    return build_info



  @staticmethod
  def start_jobs(jobs: list[Job], job_options: dict[str, Any], blocking=True):
    build_infos = [job.start(blocking=False) for job in jobs]
    if blocking:
      for build_info in build_infos:
        wait_for_build(build_info)


  @staticmethod
  def stop_jobs(jobs: list[Job], job_options: dict[str, Any]):
    raise NotImplementedError("The Windows runner can't stop its Jenkins builds: stop them in Jenkins")


  @classmethod
  def doctor(cls, job_options: dict[str, Any], test_job: bool = False) -> Iterable[Check]:
    """
    The Jenkins job is configured and exists, and the Windows hosts get Windows paths. QA-Board starts the builds
    with its own Jenkins credentials (JENKINS_AUTH): only a test build (test_job) checks them.
    """
    import requests
    from urllib.parse import urlsplit
    from qaboard.checks import OK, WARNING, ERROR
    from qaboard.doctor import docs, describe_error, mask_url_password, TIMEOUT
    from qaboard.compat import mappings
    page = docs('jenkins-integration')
    snippet = ("runners:\n  default: local   # the runner is named windows: qa batch --runner windows <batch>\n  jenkins:\n"
               "    build_url: https://jenkins.example.com/job/my-team/job/WindowsExecutor\n    token: \"<the job's 'Trigger builds remotely' token>\"")
    # Like get_jenkins_config: with one of the environment variables, qaboard.yaml's settings are ignored
    env = {key: os.environ[name] for key, name in (('build_url', 'QA_RUNNERS_JENKINS_BUILD_URL'), ('token', 'QA_RUNNERS_JENKINS_TOKEN')) if name in os.environ}
    settings = env if env else {key: job_options[key] for key in ('build_url', 'token') if job_options.get(key)}
    source = "QA_RUNNERS_JENKINS_BUILD_URL" if env else "runners.jenkins in qaboard.yaml"
    build_url = settings.get('build_url')
    if not build_url:
      ignored = " QA_RUNNERS_JENKINS_TOKEN is set without QA_RUNNERS_JENKINS_BUILD_URL: then qa ignores qaboard.yaml." if env else ''
      yield Check("Jenkins job", ERROR, f"No Jenkins job to send the runs to: runners.jenkins.build_url isn't set.{ignored}",
                  fix=f"In qaboard.yaml:\n{snippet}\nOr set QA_RUNNERS_JENKINS_BUILD_URL and QA_RUNNERS_JENKINS_TOKEN.\nDocs: {page}")
      return
    # build_url may have credentials (user:token@)
    shown_url = mask_url_password(str(build_url))
    parts = urlsplit(str(build_url))
    if parts.scheme not in ('http', 'https') or not parts.hostname:
      yield Check("Jenkins job", ERROR, f"build_url isn't a Jenkins job's URL: {shown_url} (from {source})", fix=f"{snippet}\nDocs: {page}")
      return
    yield Check("Jenkins job", OK, f"{shown_url} (from {source})")
    if not settings.get('token'):
      yield Check("Jenkins token", WARNING, "No token for the job's \"Trigger builds remotely\": QA-Board uses its own (JENKINS_BUILD_TOKEN), if its admins set one.",
                  fix=f"Give the job's token in runners.jenkins.token (or QA_RUNNERS_JENKINS_TOKEN).\nDocs: {page}#creating-a-build-job-that-qa-will-use")

    # qa prints the builds' logs from there
    try:
      r = requests.get(f"{str(build_url).rstrip('/')}/api/json", timeout=TIMEOUT, hooks=LOG_HOOKS)
      if r.status_code == 404:
        yield Check("Jenkins", ERROR, f"Jenkins answered 404 for {shown_url}: there is no such job.",
                    fix="Copy the job's URL from Jenkins. Jobs in folders look like https://jenkins.example.com/job/folder/job/name")
      elif r.status_code in (200, 401, 403):
        yield Check("Jenkins", OK, f"{parts.hostname} answers" + (" (it needs credentials: QA-Board uses its own)" if r.status_code != 200 else ''))
      else:
        yield Check("Jenkins", WARNING, f"Jenkins answered {r.status_code} for {shown_url}.", fix=f"Check that you can open {shown_url} in your browser.")
    except requests.RequestException as e:
      yield Check("Jenkins", WARNING, f"Can't reach {parts.hostname} from here ({describe_error(e)}): QA-Board starts the builds, but qa prints their logs from there.",
                  fix=f"Check that you can open {shown_url} from this machine (proxy, VPN...).")

    # Without a token, QA-Board only starts the jobs listed in the project's qaboard.yaml
    from qaboard.api import qa_token
    if env and env.get('build_url') and env['build_url'] != job_options.get('build_url') and not qa_token:
      yield Check("Jenkins permissions", WARNING, "QA_RUNNERS_JENKINS_BUILD_URL isn't the job in qaboard.yaml: without a token, QA-Board only starts the jobs listed there.",
                  fix=f"Sign in: qa auth login (in CI: set QABOARD_TOKEN), or put the job in runners.jenkins.build_url.\nDocs: {page}")

    # The runs' commands and logs use Windows paths
    cwd = str(job_options.get('cwd') or os.getcwd())
    if os.name != 'nt':
      windows_cwd = linux_to_windows(cwd)
      if not any(cwd.startswith(linux) for _, linux in mappings) and windows_cwd == cwd.replace('/', '\\'):
        yield Check("Windows paths", WARNING, f"qa doesn't know the Windows path of {cwd}: the Windows hosts would get {windows_cwd}.",
                    fix=("Run qa batch from a shared drive the Windows hosts see, and ask your QA-Board admins for its path mapping:\n"
                         "QABOARD_PATH_MAPPINGS is a JSON list of [Windows prefix, Linux prefix], e.g.\n"
                         "  export QABOARD_PATH_MAPPINGS='[[\"\\\\\\\\server\\\\share\", \"/mnt/share\"]]'\n"
                         "Your organization's site package can set it."))
      else:
        yield Check("Windows paths", OK, f"{cwd} is {windows_cwd} on Windows")

    if test_job:
      yield from cls.doctor_test_job(job_options)


  @classmethod
  def doctor_test_job(cls, job_options: dict[str, Any]) -> Iterable[Check]:
    """Starts a build that says where it runs, as who, if it sees the batch's folder and `qa`. Waits 10 minutes at most."""
    from qaboard.checks import OK, WARNING, ERROR
    from qaboard.doctor import docs, make_test_dir, remove_test_dir
    name = "Jenkins test build"
    try:
      test_dir, existing = make_test_dir(job_options)
    except OSError as e:
      yield Check(name, ERROR, f"Can't create the test build's folder: {e}", fix="Fix the storage first (see above).")
      return
    try: # the build writes there
      test_dir.chmod(0o777)
    except OSError:
      pass
    result = test_dir / 'result.txt'
    keep = False
    try:
      windows_result = bat_value(linux_to_windows_path(result))
      with (test_dir / 'run.bat').open('w', newline='\r\n') as f:
        f.write("\n".join([
          "@echo off",
          f'echo user: %USERNAME%> "{windows_result}"',
          f'echo host: %COMPUTERNAME%>> "{windows_result}"',
          f'where qa >nul 2>&1 && (echo qa: found>> "{windows_result}") || (echo qa: not found>> "{windows_result}")',
        ]))
      try:
        build_info = trigger_run(task=str(linux_to_windows_path(test_dir / 'run.bat')))
      except SystemExit:
        yield Check(name, ERROR, "QA-Board couldn't start the test build: see why above.",
                    fix=f"QA-Board starts builds with its Jenkins credentials (JENKINS_AUTH): if they are refused, tell your QA-Board admins.\nDocs: {docs('jenkins-integration')}")
        return
      url = build_info.get('web_url') or build_info.get('url')
      try:
        status = _poll_jenkins_status(build_info, timeout_seconds=600, interval_seconds=10)
      except SystemExit:
        status = 'unknown'
      if status in ACTIVE_BUILD_STATUSES:
        # qa can't stop Jenkins builds: we keep its folder, so that it doesn't fail on a missing folder
        keep = True
        yield Check(name, WARNING, f"The test build is still {status} after 10 minutes: {url}",
                    fix=f"Stop it in Jenkins if it's stuck: {url}\nThen delete its folder: rm -r {test_dir}")
        return
      if status != 'success':
        yield Check(name, ERROR, f"The test build ended as {status}: {url}", fix=f"See its console: {url}console" if url else "See the build's console in Jenkins.")
        return
      if not result.exists():
        yield Check(name, ERROR, f"The test build ran, but {result} isn't there: the Windows host doesn't see {test_dir} as {linux_to_windows_path(test_dir)}.",
                    fix=f"The build's command must mount the shared drives (net use \\\\server\\share), and QABOARD_PATH_MAPPINGS must map them.\nSee the build's console: {url}console")
        return
      found = dict(line.strip().split(': ', 1) for line in result.read_text(errors='replace').splitlines() if ': ' in line)
      where = f"on {found.get('host', '?')} as {found.get('user', '?')}"
      if found.get('qa') != 'found':
        yield Check(name, ERROR, f"A test build ran {where}, but `qa` isn't on its PATH: the runs would fail.",
                    fix="Install qaboard on the Windows hosts (pip install qaboard), for the user that runs the builds.")
        return
      yield Check(name, OK, f"A test build ran {where}, and found qa")
    finally:
      if not keep:
        remove_test_dir(test_dir, existing)
