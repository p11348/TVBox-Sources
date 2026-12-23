"""把 output/ 下的直播源文件同步到凯速网 KStore，覆盖同名文件并保持直链不变。

环境变量：
  KSTORE_TOKEN  必需，形如 "11-xxxxxxxx"（my.ksust.com → KStore 管理页获取）
  KSTORE_DIR    可选，目标目录 ID，默认 0（根目录）
  KSTORE_FILES  可选，逗号分隔的文件名，默认 live.m3u,live.txt

覆盖策略：先上传为临时名 → 删除旧同名文件 → 重命名为正式名 → 开启直链，
避免上传失败时把原有文件先删掉造成空档；直链按 uid+路径生成，同名覆盖后地址不变。
"""
import os
import sys
import requests

API = "https://api.kstore.space/api/v1/file"
NODE_LIST = "https://api.kstore.space/api/v1/util/node/list"
UPLOAD_FALLBACK = "https://upload.kstore.dev/upload"
TIMEOUT = 120


def _ok(resp, label):
    try:
        d = resp.json()
    except Exception:
        raise RuntimeError(f"{label}: 非 JSON 响应 HTTP {resp.status_code} {resp.text[:200]}")
    if (resp.status_code != 200 or d.get("success") is False
            or d.get("status", 200) != 200 or d.get("code", 0) != 0):
        raise RuntimeError(f"{label}: HTTP {resp.status_code} {str(d)[:300]}")
    return d.get("data")


def upload_node(token):
    """从节点列表取当前可用的上传节点，避免写死域名失效"""
    try:
        r = requests.get(NODE_LIST, params={"access_token": token}, timeout=TIMEOUT)
        nodes = _ok(r, "获取节点列表") or []
        for n in nodes:
            if n.get("type") == "upload" and n.get("status") == "ok" and n.get("url"):
                return n["url"].rstrip("/")
    except Exception as e:
        print(f"[sync_kstore] 读取上传节点失败，使用默认节点: {e}")
    return UPLOAD_FALLBACK


def list_dir(token, dir_id):
    r = requests.get(f"{API}/list/{dir_id}", params={"access_token": token}, timeout=TIMEOUT)
    data = _ok(r, "列出目录") or {}
    return data.get("list") or []


def find_file(items, name):
    for it in items:
        if it.get("type") == "file" and it.get("name") == name:
            return it
    return None


def delete_file(token, file_id):
    r = requests.post(f"{API}/delete", params={"access_token": token, "fileId": file_id}, timeout=TIMEOUT)
    _ok(r, f"删除文件 {file_id}")


def rename_file(token, file_id, name):
    r = requests.post(f"{API}/rename", params={"access_token": token, "fileId": file_id, "name": name}, timeout=TIMEOUT)
    _ok(r, f"重命名 {file_id} -> {name}")


def set_direct(token, file_id):
    r = requests.post(f"{API}/direct", params={"access_token": token, "fileId": file_id, "isDirect": 1}, timeout=TIMEOUT)
    _ok(r, f"开启直链 {file_id}")


def upload_file(token, dir_id, upload_base, local_path, remote_name):
    with open(local_path, "rb") as f:
        r = requests.post(
            f"{upload_base}/{dir_id}",
            params={"access_token": token},
            files={"file": (remote_name, f)},
            timeout=TIMEOUT,
        )
    data = _ok(r, f"上传 {remote_name}") or {}
    fid = data.get("id")
    if not fid:
        raise RuntimeError(f"上传 {remote_name} 未返回文件 id: {data}")
    return fid


def main():
    token = (os.environ.get("KSTORE_TOKEN") or "").strip()
    if not token:
        print("[sync_kstore] 未配置 KSTORE_TOKEN，跳过同步")
        return 0
    dir_id = (os.environ.get("KSTORE_DIR") or "0").strip() or "0"
    files = [x.strip() for x in (os.environ.get("KSTORE_FILES") or "live.m3u,live.txt").split(",") if x.strip()]
    out_dir = os.environ.get("KSTORE_LOCAL_DIR") or "output"

    summary = []
    upload_base = upload_node(token)
    print(f"[sync_kstore] 上传节点: {upload_base}")
    for name in files:
        local_path = os.path.join(out_dir, name)
        if not os.path.isfile(local_path):
            print(f"[sync_kstore] 跳过不存在的文件 {local_path}")
            continue
        tmp_name = f".{name}.uploading"
        items = list_dir(token, dir_id)
        old = find_file(items, name)
        stale = find_file(items, tmp_name)
        if stale:
            delete_file(token, stale["id"])

        new_id = upload_file(token, dir_id, upload_base, local_path, tmp_name)
        if old:
            delete_file(token, old["id"])
        rename_file(token, new_id, name)
        set_direct(token, new_id)

        final = find_file(list_dir(token, dir_id), name)
        url = (final or {}).get("downloadUrl") or ""
        print(f"[sync_kstore] {name} -> id={new_id} {url}")
        summary.append(f"- `{name}`: {url}" if url else f"- `{name}`: 同步完成")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path and summary:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("## 凯速网(KStore) 同步结果\n\n" + "\n".join(summary) + "\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"[sync_kstore] 同步失败: {e}", file=sys.stderr)
        sys.exit(1)
