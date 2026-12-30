"""Bounded static analysis of Python HTTP calls for Trusted Destinations.

Expand only statically resolvable statements. A credential is a reference, never
a value. A response can feed local processing but cannot build another request.
Emit a closed program from checked literals and fixed operations only.
"""
import ast
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit


def require(condition):
    if not condition:
        raise ValueError("Unverified authentication flow")


@dataclass(frozen=True)
class Credential:
    key: str
    path: str = ""
    prefix: str = ""


@dataclass(frozen=True)
class Request:
    url: str
    method: str
    credential: Credential
    header: str
    headers: dict
    data: bytes | None


@dataclass(frozen=True)
class Output:
    name: str
    kind: str


def _name(node):
    require(isinstance(node, ast.Name))
    return node.id


def _path(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return _path(node.value) + "." + node.attr
    return ""


def _file(node):
    """Recognize a URL credential store in the current user's home directory."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "strip":
        require(not node.args and not node.keywords)
        node = node.func.value
    require(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "read_text" and not node.args and not node.keywords)
    path = node.func.value
    require(isinstance(path, ast.Call) and _path(path.func) == "pathlib.Path"
            and len(path.args) == 1 and not path.keywords)
    value = ast.literal_eval(path.args[0])
    require(re.fullmatch(r"/(?:home|Users)/[\w.-]+/\.(?:[\w-]+-)?credentials(?:[-.][\w-]+)?", value))
    require(".." not in value)
    return value


def _fallback(body, env):
    """A helper returning an env value or extracting a URL password from a file.

    Never execute the supplied regex on the credential store. The runner checks
    the scheme, hostname and port of each entry before accepting its password.
    """
    require(len(body) == 5 and isinstance(body[1], ast.If))
    first, branch, read, search, result = body
    require(all(isinstance(s, ast.Assign) and len(s.targets) == 1 for s in (first, read, search)))
    var, filevar, found = (_name(s.targets[0]) for s in (first, read, search))
    require(len({var, filevar, found}) == 3 and isinstance(env, Credential))
    require(_name(branch.test) == var and not branch.orelse and len(branch.body) == 1
            and isinstance(branch.body[0], ast.Return) and _name(branch.body[0].value) == var)
    path = _file(read.value)
    tests = search.value
    if isinstance(tests, ast.BoolOp):
        require(isinstance(tests.op, ast.Or))
        tests = tests.values
    else:
        tests = [tests]
    for test in tests:
        require(isinstance(test, ast.Call) and _path(test.func) == "re.search"
                and len(test.args) == 2 and not test.keywords and _name(test.args[1]) == filevar)
        pattern = ast.literal_eval(test.args[0])
        require(type(pattern) is str and pattern.endswith("([^@]+)@"))
        scheme = pattern.removesuffix("([^@]+)@")
        require(scheme == r"://[^:]+:" or re.fullmatch(r"[\w-]+:", scheme))
    require(isinstance(result, ast.Return))
    expected = ast.parse(f'{found}.group(1) if {found} else ""', mode="eval").body
    require(ast.dump(result.value) == ast.dump(expected))
    return Credential(env.key, path)


class Analyzer:
    def __init__(self, normalize, methods):
        self.normalize = normalize
        self.methods = methods
        self.imports = set()
        self.functions = {}
        self.globals = {}
        self.lines = []
        self.targets = []
        self.steps = 0
        self.depth = 0
        self.size = 0

    def tick(self):
        self.steps += 1
        require(self.steps <= 4096)

    def emit(self, expression, kind):
        self.size += len(expression)
        require(self.size <= 65536)
        name = f"v{len(self.lines)}"
        self.lines.append(f"{name} = {expression}")
        return Output(name, kind)

    def analyze(self, code, tool):
        require(not re.search(r"(?m)^[ \t]*#.*coding[:=]", code))
        tree = ast.parse(code)
        require(sum(1 for _ in ast.walk(tree)) <= 1200)
        self.block(tree.body, self.globals)
        require(self.targets)
        targets = list({(t["origin"], t["credential"], t["method"], t.get("credential_file")): t
                        for t in self.targets}.values())
        candidate = targets[0] if len(targets) == 1 else {"targets": targets}
        source = _RUNNER + "\n".join(self.lines) + "\n"
        if tool == "bash":
            source = "python3 -I - <<'EVONIC_HTTP'\n" + source + "EVONIC_HTTP\n"
        return candidate, source

    def block(self, statements, scope):
        for stmt in statements:
            self.tick()
            if isinstance(stmt, ast.Import):
                require(not self.depth)
                for item in stmt.names:
                    require(not item.asname and item.name in {"os", "json", "re", "pathlib", "urllib.request", "requests"})
                    self.imports.add(item.name)
            elif isinstance(stmt, ast.FunctionDef):
                args = stmt.args
                require(not self.depth and not stmt.decorator_list and not stmt.returns
                        and not (args.kwonlyargs or args.posonlyargs or args.vararg or args.kwarg or args.defaults)
                        and all(not a.annotation for a in args.args) and stmt.name not in self.functions)
                self.functions[stmt.name] = stmt
            elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                name = _name(stmt.targets[0])
                require(name not in self.functions and name not in {"requests", "os", "json", "urllib", "re", "pathlib", "print"})
                scope[name] = self.value(stmt.value, scope)
            elif isinstance(stmt, ast.For) and not stmt.orelse:
                values = self.value(stmt.iter, scope)
                require(type(values) in (tuple, list) and 1 <= len(values) <= 32)
                for item in values:
                    require(type(item) in (str, int))
                    scope[_name(stmt.target)] = item
                    returned = self.block(stmt.body, scope)
                    if returned is not None:
                        return returned
            elif isinstance(stmt, ast.If):
                condition = self.value(stmt.test, scope)
                require(type(condition) in (str, int, bool))
                returned = self.block(stmt.body if condition else stmt.orelse, scope)
                if returned is not None:
                    return returned
            elif isinstance(stmt, ast.Return) and self.depth:
                return self.value(stmt.value, scope)
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                require(isinstance(self.value(stmt.value, scope), Output))
            else:
                raise ValueError("Unsupported statement")

    def value(self, node, scope):
        self.tick()
        val = lambda n: self.value(n, scope)
        if isinstance(node, ast.Constant) and type(node.value) in (str, int, bool, float, type(None)):
            return node.value
        if isinstance(node, ast.Name):
            return scope[node.id]
        if isinstance(node, (ast.List, ast.Tuple)):
            return [val(i) for i in node.elts]
        if isinstance(node, ast.Dict):
            result = {}
            for key, value in zip(node.keys, node.values):
                k = val(key)
                require(type(k) is str and k not in result)
                result[k] = val(value)
            return result
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or) and len(node.values) == 2:
            ref = val(node.values[0])
            require(isinstance(ref, Credential) and not ref.prefix and not ref.path)
            return Credential(ref.key, _file(node.values[1]))
        if isinstance(node, ast.JoinedStr):
            parts = []
            for part in node.values:
                if isinstance(part, ast.FormattedValue):
                    require(part.conversion == -1 and part.format_spec is None)
                    item = val(part.value)
                    require(type(item) in (str, int, Credential))
                    if isinstance(item, Credential):
                        require(parts == ["Bearer "] and part is node.values[-1] and not item.prefix)
                        return Credential(item.key, item.path, "Bearer ")
                    # Interpolated path components cannot change an already
                    # established authority. Complete base URLs can be variables.
                    base = "".join(parts)
                    require(not parts or "/" in base.partition("://")[2]
                            or (base == "https://" and type(item) is str and "." in item
                                and re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", item)))
                    parts.append(str(item))
                else:
                    parts.append(val(part))
            require(sum(map(len, parts)) <= 4096)
            return "".join(parts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = val(node.left), val(node.right)
            if left == "Bearer " and isinstance(right, Credential) and not right.prefix:
                return Credential(right.key, right.path, left)
            require(type(left) is type(right) is str and len(left) + len(right) <= 4096)
            return left + right
        if isinstance(node, ast.Subscript):
            if _path(node.value) == "os.environ":
                return self.credential(val(node.slice))
            obj = val(node.value)
            if isinstance(obj, Output) and obj.kind == "lines" and isinstance(node.slice, ast.Slice):
                sl = node.slice
                require(sl.step is None and sl.upper is None)
                start = ast.literal_eval(sl.lower)
                require(type(start) is int and -100 <= start < 0)
                return self.emit(f"{obj.name}[{start}:]", "filtered")
            key = val(node.slice)
            require(type(key) in (str, int))
            if isinstance(obj, Output) and obj.kind == "json":
                return self.emit(f"{obj.name}[{key!r}]", "json")
            require(type(obj) in (list, dict))
            return obj[key]
        if isinstance(node, ast.ListComp):
            return self.filter_lines(node, scope)
        if isinstance(node, ast.Attribute) and node.attr in ("text", "status_code"):
            obj = val(node.value)
            require(isinstance(obj, Output) and obj.kind == "requests")
            return self.emit(f"{obj.name}.{node.attr}", "text" if node.attr == "text" else "status")
        if isinstance(node, ast.Call):
            return self.call(node, scope)
        raise ValueError("Unsupported expression")

    def credential(self, key):
        require("os" in self.imports and re.fullmatch(r"[A-Z_][A-Z0-9_]{0,95}", key))
        return Credential(key)

    def filter_lines(self, node, scope):
        require(len(node.generators) == 1)
        gen = node.generators[0]
        require(not gen.is_async and len(gen.ifs) == 1 and _name(gen.target) == _name(node.elt))
        source = gen.iter
        require(isinstance(source, ast.Call) and isinstance(source.func, ast.Attribute)
                and source.func.attr == "splitlines" and not source.args and not source.keywords)
        text = self.value(source.func.value, scope)
        test = gen.ifs[0]
        require(isinstance(text, Output) and text.kind == "text" and isinstance(test, ast.Call)
                and _path(test.func) == "re.search" and not test.keywords and len(test.args) == 2
                and _name(test.args[1]) == _name(gen.target))
        pattern = self.value(test.args[0], scope)
        require(re.fullmatch(r"[a-zA-Z0-9_-]{1,80}(?:\|[a-zA-Z0-9_-]{1,80}){0,31}", pattern))
        return self.emit(f"[line for line in {text.name}.splitlines() if re.search({pattern!r}, line)]", "lines")

    def call(self, node, scope):
        name = _path(node.func)
        args = [self.value(a, scope) for a in node.args]
        kw = {k.arg: self.value(k.value, scope) for k in node.keywords}
        require(None not in kw and len(kw) == len(node.keywords))
        if name in ("os.getenv", "os.environ.get"):
            require(not kw and len(args) == 1)
            return self.credential(args[0])
        if name in self.functions:
            fn = self.functions[name]
            require(self.depth < 5 and not kw and len(fn.args.args) == len(args))
            local = {**self.globals, **{a.arg: v for a, v in zip(fn.args.args, args)}}
            self.depth += 1
            try:
                if (len(fn.body) == 5 and isinstance(fn.body[0], ast.Assign) and isinstance(fn.body[1], ast.If)
                        and isinstance(fn.body[2], ast.Assign) and "pathlib" in self.imports):
                    return _fallback(fn.body, self.value(fn.body[0].value, local))
                return self.block(fn.body, local)
            finally:
                self.depth -= 1
        if name == "range":
            require(not kw and 1 <= len(args) <= 3 and all(type(x) is int for x in args))
            r = range(*args)
            require(len(r) <= 32)
            return list(r)
        if name == "str" and not kw and len(args) == 1 and type(args[0]) in (str, int):
            return str(args[0])
        if name == "requests.request":
            require(len(args) == 2 and type(args[0]) is str and args[0].upper() in self.methods)
            return self.request("requests." + args[0].lower(), args[1:], kw)
        if name == "urllib.request.Request" or name in {"requests." + m.lower() for m in self.methods}:
            return self.request(name, args, kw)
        if name == "urllib.request.urlopen":
            require("urllib.request" in self.imports and len(args) == 1 and isinstance(args[0], Request)
                    and set(kw) <= {"timeout"})
            return self.send(args[0], kw.get("timeout", 30), "urllib")
        require(not kw)
        if name == "print":
            fields = []
            for item in args:
                if isinstance(item, Output):
                    require(item.kind in {"json", "status", "filtered"})
                    fields.append(item.name)
                else:
                    require(type(item) in (str, int, bool))
                    fields.append(repr(item))
            return self.emit(f"show({', '.join(fields)})", "void")
        if name == "json.dumps" and len(args) == 1:
            return self.payload(args[0])
        if name in ("json.load", "json.loads") and len(args) == 1:
            obj = args[0]
            require(isinstance(obj, Output) and obj.kind in {"urllib", "text", "bytes"})
            require((name == "json.load") == (obj.kind == "urllib"))
            return self.emit(f"{name}({obj.name})", "json")
        if name == "re.sub" and len(args) == 3:
            pattern, replacement, obj = args
            require(isinstance(obj, Output) and obj.kind == "text" and type(replacement) is str
                    and re.fullmatch(r"[a-zA-Z0-9 _-]{0,64}", replacement))
            require(pattern == r"\x1b\[[0-9;]*[a-zA-Z]" or re.fullmatch(r"[a-zA-Z0-9 _-]{1,80}", pattern))
            return self.emit(f"re.sub({pattern!r}, {replacement!r}, {obj.name})", "text")
        require(isinstance(node.func, ast.Attribute))
        obj = self.value(node.func.value, scope)
        attr = node.func.attr
        if type(obj) is str:
            if attr == "encode" and not args:
                return obj.encode()
            if attr == "join" and len(args) == 1 and isinstance(args[0], Output) and args[0].kind == "filtered":
                return self.emit(f"{obj!r}.join({args[0].name})", "filtered")
        require(isinstance(obj, Output))
        if attr == "read" and obj.kind == "urllib" and not args:
            return self.emit(f"{obj.name}.read()", "bytes")
        if attr == "decode" and obj.kind == "bytes" and args in ([], ["utf-8"], ["utf-8", "replace"]):
            return self.emit(f"{obj.name}.decode(*{args!r})", "text")
        if attr == "json" and obj.kind == "requests" and not args:
            return self.emit(f"{obj.name}.json()", "json")
        if attr == "get" and obj.kind == "json" and len(args) in (1, 2) and all(type(i) in (str, int) for i in args):
            return self.emit(f"{obj.name}.get(*{args!r})", "json")
        raise ValueError("Unsupported method")

    def request(self, name, args, kw):
        require(len(args) == 1 and type(args[0]) is str)
        url = args[0]
        require(re.fullmatch(r"https://[a-zA-Z0-9.:-]+(?:/[a-zA-Z0-9_./~%-]*)?(?:\?[a-zA-Z0-9_.~%=&+-]+)?", url))
        self.normalize(urlsplit(url).netloc, False)
        headers = kw.pop("headers", None)
        require(type(headers) is dict)
        public = {}
        auth = None
        for key, value in headers.items():
            if isinstance(value, Credential):
                require(auth is None)
                if key.lower() == "authorization":
                    require(value.prefix == "Bearer ")
                else:
                    require(key.lower() in {"private-token", "x-api-key", "api-key", "x-auth-token", "x-access-token"}
                            and not value.prefix)
                auth = (key, value)
            else:
                require(key.lower() in {"content-type", "accept"} and type(value) is str
                        and value.isascii() and value.isprintable())
                public[key] = value
        require(auth is not None)
        header, credential = auth
        if name == "urllib.request.Request":
            require("urllib.request" in self.imports and set(kw) <= {"data", "method"})
            data = kw.get("data")
            require(data is None or type(data) is bytes)
            method = kw.get("method", "POST" if data is not None else "GET")
        else:
            require("requests" in self.imports and set(kw) <= {"timeout", "allow_redirects", "json"}
                    and kw.get("allow_redirects", False) is False)
            method = name.split(".")[1].upper()
            data = self.payload(kw["json"]).encode() if "json" in kw else None
            if data is not None:
                public.setdefault("Content-Type", "application/json")
        require(method in self.methods and (method != "GET" or data is None))
        request = Request(url, method, credential, header, public, data)
        if name == "urllib.request.Request":
            return request
        return self.send(request, kw.get("timeout", 30), "requests")

    def payload(self, value):
        # Bound the expanded size even for nested containers sharing references.
        chunks = []
        size = 0
        for chunk in json.JSONEncoder(allow_nan=False).iterencode(value):
            size += len(chunk)
            require(size <= 16384)
            chunks.append(chunk)
        return "".join(chunks)

    def send(self, request, timeout, client):
        require(len(self.targets) < 32 and type(timeout) is int and 1 <= timeout <= 120)
        origin = self.normalize(urlsplit(request.url).netloc, False)
        ref = request.credential
        target = dict(origin=origin, credential=ref.key, method=request.method)
        if ref.path:
            target["credential_file"] = ref.path.rsplit("/", 1)[-1]
        self.targets.append(target)
        params = (client, request.method, request.url, request.header, ref.key, ref.prefix,
                  ref.path, request.headers, request.data, timeout)
        return self.emit(f"send(*{params!r})", client)


# Executed in the agent's environment. Only the fixed prelude and expressions
# emitted above reach the interpreter. Secrets stay out of the analysis process.
_RUNNER = r'''
import os, pathlib, re, stat, urllib.parse, urllib.request, json

def token(key, path, url):
    value = os.environ.get(key)
    if value:
        return value
    if not path:
        raise SystemExit("Missing authentication credential.")
    target = urllib.parse.urlsplit(url)
    file = pathlib.Path(path)
    if file.parent != pathlib.Path.home() or file.resolve() != file:
        raise SystemExit("Credential file is outside the current home directory.")
    fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size > 65536:
            raise SystemExit("Invalid credential file.")
        for line in stream:
            line = line.strip()
            if not line.isascii() or not line.isprintable() or line.count("@") != 1:
                continue
            try:
                entry = urllib.parse.urlsplit(line)
                if (entry.scheme == "https" and entry.hostname == target.hostname
                        and (443 if entry.port is None else entry.port) == (target.port or 443)
                        and entry.path in ("", "/") and not entry.query and not entry.fragment
                        and entry.password):
                    return urllib.parse.unquote(entry.password)
            except ValueError:
                continue
    raise SystemExit("No credential for this HTTPS origin.")

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

secrets = set()
def send(client, method, url, header, key, prefix, path, headers, data, timeout):
    secret = token(key, path, url)
    if not secret or not secret.isascii() or not secret.isprintable():
        raise SystemExit("Invalid authentication credential.")
    secrets.add(secret)
    if client == "requests":
        import requests
        headers[header] = prefix + secret
        with requests.Session() as session:
            session.trust_env = False
            return session.request(method, url, data=data, headers=headers, allow_redirects=False, timeout=timeout)
    req = urllib.request.Request(url, method=method, headers=headers, data=data)
    req.add_unredirected_header(header, prefix + secret)
    return urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout)

def show(*values):
    output = " ".join(map(str, values))
    for secret in sorted(secrets, key=len, reverse=True):
        output = output.replace(secret, "[REDACTED]")
    print(output)

'''
