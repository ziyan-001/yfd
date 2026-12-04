# -*- coding: utf-8 -*-
"""embedding：本地 embedding 模型封装（默认 BAAI/bge-large-zh-v1.5）。

选型（2026-12-01 与用户确认）：
  - 主模型 BAAI/bge-large-zh-v1.5：326M 参数 / 1024 维 / 中文检索优秀，
    后续召回主力。本机 RTX 3050 Laptop 4GB 显存，FP16 约占 660MB，无压力。
  - 备选：BAAI/bge-base-zh-v1.5（102M/768维，更轻）、BAAI/bge-m3（568M，顶格质量）。

**重要：运行时绝不自动联网下载**（本机 C 盘仅剩 2.5GB，自动下载有爆盘风险）。
SentenceTransformer 以 local_files_only=True 加载：模型必须先手动下载到本地，
加载失败 → is_available=False，调用方据此降级（dedup 退化为 MinHash、
cache 退化为 hash_exact），不阻塞主链路。

配置（环境变量）：
  EMBEDDING_MODEL       模型名或**本地路径**，默认 <项目>/models/bge-large-zh-v1.5
  EMBEDDING_DEVICE      cpu / cuda / auto，默认 auto（有 CUDA 则用 GPU）
  EMBEDDING_BATCH_SIZE  编码批大小，默认 32

手动下载到 D 盘（先设环境变量，再执行，全程不碰 C 盘）：
  $env:HF_HOME = "D:\Personal\yfd\.hf_cache"
  $env:HF_ENDPOINT = "https://hf-mirror.com"
  huggingface-cli download BAAI/bge-large-zh-v1.5 --local-dir "D:\Personal\yfd\knowledge\models\bge-large-zh-v1.5"
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

_EMBEDDER: Optional["LocalEmbedder"] = None

# 默认本地模型目录：<knowledge>/models/bge-large-zh-v1.5
_DEFAULT_LOCAL_PATH = str(Path(__file__).parent / "models" / "bge-large-zh-v1.5")
_DEFAULT_MODEL = "BAAI/bge-large-zh-v1.5"

# bge v1.5 非对称检索（query vs passage）需给 query 加此前缀；passage 与对称
# 场景（dedup / cache，passage vs passage）不加前缀，保持口径一致。
RETRIEVAL_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："


def _resolve_device(requested: str) -> str:
    if requested and requested != "auto":
        return requested
    try:
        import torch
        if torch.cuda.is_available():
            return "cuda"
    except Exception:
        pass
    return "cpu"


class LocalEmbedder:
    def __init__(self, model_name_or_path: Optional[str] = None):
        self.model_name_or_path = (
            model_name_or_path
            or os.getenv("EMBEDDING_MODEL")
            or _DEFAULT_LOCAL_PATH
        )
        self.device = _resolve_device(os.getenv("EMBEDDING_DEVICE", "auto"))
        self.batch_size = int(os.getenv("EMBEDDING_BATCH_SIZE", "32"))
        self._model = None
        self._available = False
        self._error = ""
        self._dim: Optional[int] = None
        self._load()

    def _load(self) -> None:
        try:
            from sentence_transformers import SentenceTransformer

            # local_files_only=True：禁止运行时联网下载，避免 C 盘爆盘
            self._model = SentenceTransformer(
                self.model_name_or_path,
                device=self.device,
                local_files_only=True,
            )
            self._available = True
            # 探测向量维度（sentence-transformers 6.x 改名，带降级兼容）
            try:
                self._dim = self._model.get_embedding_dimension()
            except AttributeError:
                try:
                    self._dim = self._model.get_sentence_embedding_dimension()
                except Exception:
                    self._dim = None
            except Exception:
                self._dim = None
        except Exception as e:
            self._available = False
            self._error = f"{type(e).__name__}: {e}"

    @property
    def is_available(self) -> bool:
        return self._available

    @property
    def error(self) -> str:
        return self._error

    @property
    def dimension(self) -> Optional[int]:
        return self._dim

    def embed(self, texts: list[str]) -> Optional[list[list[float]]]:
        """批量编码，返回归一化向量列表；不可用时返回 None。"""
        if not self._available or not texts:
            return None
        vecs = self._model.encode(
            texts, batch_size=self.batch_size, normalize_embeddings=True,
            show_progress_bar=False,
        )
        return [v.tolist() for v in vecs]

    def embed_one(self, text: str) -> Optional[list[float]]:
        res = self.embed([text])
        return res[0] if res else None

    def embed_query(self, text: str) -> Optional[list[float]]:
        """检索场景：给 query 加 bge 指令前缀后编码（非对称 query-passage）。"""
        return self.embed_one(RETRIEVAL_QUERY_PREFIX + text)

    def similarity(self, a: list[float], b: list[float]) -> float:
        """余弦相似度（向量已归一化时等于点积）。"""
        return sum(x * y for x, y in zip(a, b))


def get_embedder() -> LocalEmbedder:
    """获取默认 embedder 单例（懒加载）。"""
    global _EMBEDDER
    if _EMBEDDER is None:
        _EMBEDDER = LocalEmbedder()
    return _EMBEDDER


def reload() -> LocalEmbedder:
    """强制重新加载模型（更换模型/路径后调用）。"""
    global _EMBEDDER
    _EMBEDDER = LocalEmbedder()
    return _EMBEDDER


if __name__ == "__main__":
    emb = get_embedder()
    print("model:", emb.model_name_or_path)
    print("device:", emb.device)
    print("available:", emb.is_available)
    print("dimension:", emb.dimension)
    if emb.is_available:
        v = emb.embed_one("测试向量生成")
        print("vec dim:", len(v) if v else None, "| first5:", v[:5] if v else None)
    else:
        print("error:", emb.error)
