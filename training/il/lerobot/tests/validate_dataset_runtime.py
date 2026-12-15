"""Runtime regression checks for LeRobot dataset, Parquet, stats, and SIL paths.

Exercises the upstream ``lerobot`` dataset code paths sensitive to pandas 3
changes (Copy-on-Write, ``StringDtype`` indices, ``aggregate_datasets`` merges,
``dataset_tools`` nested stats unpacking, and ``pyarrow.parquet`` cross-reader
compatibility in SIL evaluation). Also replays the batched video metadata
``combine_first`` sequence, whose upstream method cannot run on a fresh dataset.
IL and VLA smokes use PyAV with their own locked packages. The VLA image
also checks TorchCodec decoding on the same synthetic videos.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from importlib.metadata import version
from pathlib import Path
from typing import Any

import av
import datasets
import lerobot
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import torch
from lerobot.datasets import aggregate, dataset_tools, io_utils
from lerobot.datasets.lerobot_dataset import LeRobotDataset, LeRobotDatasetMetadata
from torch.utils.data import DataLoader

from evaluation.sil.scripts.run_evaluation import _load_task_metadata

_FPS = 10
_IMG_HEIGHT = 32
_IMG_WIDTH = 32
_VIDEO_KEY = "observation.image"
_SYNTHETIC_TASK = "push the T block to the target"

_FEATURES: dict[str, dict[str, Any]] = {
    "observation.state": {
        "dtype": "float32",
        "shape": (2,),
        "names": ["x", "y"],
    },
    "action": {
        "dtype": "float32",
        "shape": (2,),
        "names": ["dx", "dy"],
    },
    _VIDEO_KEY: {
        "dtype": "video",
        "shape": (_IMG_HEIGHT, _IMG_WIDTH, 3),
        "names": ["height", "width", "channels"],
    },
}


def _make_frame(episode_idx: int, frame_idx: int, task: str) -> dict[str, Any]:
    phase = float(episode_idx * 10 + frame_idx) * 0.25
    state = np.array([np.sin(phase), np.cos(phase)], dtype=np.float32)
    action = np.array([np.cos(phase), -np.sin(phase)], dtype=np.float32)
    img = np.zeros((_IMG_HEIGHT, _IMG_WIDTH, 3), dtype=np.uint8)
    img[:, :, 0] = (episode_idx * 40 + frame_idx * 17) % 256
    img[:, :, 1] = (frame_idx * 31 + 20) % 256
    img[:, :, 2] = (episode_idx * 60 + 50) % 256
    return {
        "observation.state": state,
        "action": action,
        _VIDEO_KEY: img,
        "task": task,
    }


def _create_dataset(
    root: Path,
    repo_id: str,
    episode_tasks: list[str],
    frames_per_episode: int = 4,
    batch_encoding_size: int = 1,
    metadata_buffer_size: int = 10,
) -> LeRobotDataset:
    dataset = LeRobotDataset.create(
        repo_id=repo_id,
        fps=_FPS,
        features=_FEATURES,
        root=root,
        robot_type="synthetic-runtime-check",
        use_videos=True,
        video_backend="pyav",
        batch_encoding_size=batch_encoding_size,
        metadata_buffer_size=metadata_buffer_size,
    )
    for ep_idx, task in enumerate(episode_tasks):
        for frame_idx in range(frames_per_episode):
            dataset.add_frame(_make_frame(ep_idx, frame_idx, task))
        dataset.save_episode()
    dataset.finalize()
    return dataset


def _write_synthetic_e2e_tasks_parquet(root: Path) -> None:
    """Mirror ``tests/e2e/_lerobot_dataset.py:_write_tasks`` without importing pytest."""
    meta_dir = root / "meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    pandas_metadata = {
        "index_columns": ["task"],
        "column_indexes": [
            {
                "name": None,
                "field_name": None,
                "pandas_type": "unicode",
                "numpy_type": "str",
                "metadata": {"encoding": "UTF-8"},
            }
        ],
        "columns": [
            {
                "name": "task_index",
                "field_name": "task_index",
                "pandas_type": "int64",
                "numpy_type": "int64",
                "metadata": None,
            },
            {
                "name": "task",
                "field_name": "task",
                "pandas_type": "object",
                "numpy_type": "str",
                "metadata": None,
            },
        ],
        "creator": {"library": "pyarrow", "version": pa.__version__},
        "pandas_version": "3.0.0",
    }
    schema = pa.schema(
        [pa.field("task_index", pa.int64()), pa.field("task", pa.large_string())],
        metadata={b"pandas": json.dumps(pandas_metadata).encode("utf-8")},
    )
    table = pa.table(
        {"task_index": pa.array([0], pa.int64()), "task": pa.array([_SYNTHETIC_TASK], pa.large_string())},
        schema=schema,
    )
    pq.write_table(table, meta_dir / "tasks.parquet")


def _check_tasks_parquet_and_reader(tmp_root: Path) -> dict[str, Any]:
    synthetic_dir = tmp_root / "synthetic_tasks"
    _write_synthetic_e2e_tasks_parquet(synthetic_dir)
    loaded_synthetic = io_utils.load_tasks(synthetic_dir)
    assert loaded_synthetic.index.name == "task", f"Unexpected index name: {loaded_synthetic.index.name!r}"
    assert list(loaded_synthetic.index) == [_SYNTHETIC_TASK]
    assert int(loaded_synthetic.loc[_SYNTHETIC_TASK].task_index) == 0

    ds_dir = tmp_root / "reader_ds"
    _create_dataset(ds_dir, "local/reader-ds", ["pick red block", "place red block"], frames_per_episode=4)
    reloaded = LeRobotDataset("local/reader-ds", root=ds_dir, video_backend="pyav")
    sample = reloaded[0]
    assert type(sample["task"]) is str, f"Expected plain str task, got {type(sample['task'])!r}"
    assert sample["task"] == "pick red block"

    loader = DataLoader(reloaded, batch_size=2, shuffle=False)
    batch = next(iter(loader))
    assert isinstance(batch["task"], list)
    assert all(type(t) is str for t in batch["task"])
    assert batch["task"] == ["pick red block", "pick red block"]

    return {
        "synthetic_index_name": loaded_synthetic.index.name,
        "synthetic_tasks": list(loaded_synthetic.index),
        "sample_task_type": type(sample["task"]).__name__,
        "sample_task": sample["task"],
        "batch_tasks": batch["task"],
        "num_frames": len(reloaded),
    }


def _check_incremental_task_insertion(tmp_root: Path) -> dict[str, Any]:
    meta_dir = tmp_root / "incremental_meta"
    meta = LeRobotDatasetMetadata.create(
        repo_id="local/incremental-meta",
        fps=_FPS,
        features=_FEATURES,
        root=meta_dir,
        robot_type="synthetic-runtime-check",
        use_videos=True,
    )
    meta.save_episode_tasks(["pick cube"])
    meta.save_episode_tasks(["place cube"])
    meta.save_episode_tasks(["pick cube", "stack cube"])

    assert meta.tasks is not None
    assert meta.tasks.index.name == "task"
    assert meta.get_task_index("pick cube") == 0
    assert meta.get_task_index("place cube") == 1
    assert meta.get_task_index("stack cube") == 2

    io_utils.write_tasks(meta.tasks, meta_dir)
    reloaded = io_utils.load_tasks(meta_dir)
    assert reloaded.index.name == "task"
    names = [reloaded.iloc[i].name for i in range(len(reloaded))]
    assert all(type(name) is str for name in names), f"Non-str names after reload: {[type(n) for n in names]}"
    mapping = {str(name): int(reloaded.loc[name].task_index) for name in names}
    assert mapping == {"pick cube": 0, "place cube": 1, "stack cube": 2}

    return {
        "index_name": reloaded.index.name,
        "task_mapping": mapping,
        "iloc_name_types": [type(n).__name__ for n in names],
    }


def _check_multi_dataset_merge(tmp_root: Path) -> tuple[Path, dict[str, Any]]:
    ds_a_dir = tmp_root / "merge_a"
    ds_b_dir = tmp_root / "merge_b"
    merged_dir = tmp_root / "merge_out"

    _create_dataset(ds_a_dir, "local/merge-a", ["pick cube", "push block"], frames_per_episode=4)
    _create_dataset(ds_b_dir, "local/merge-b", ["push block", "stack cube"], frames_per_episode=4)

    aggregate.aggregate_datasets(
        repo_ids=["local/merge-a", "local/merge-b"],
        aggr_repo_id="local/merged",  # cspell:ignore aggr
        roots=[ds_a_dir, ds_b_dir],
        aggr_root=merged_dir,
    )

    merged_tasks = io_utils.load_tasks(merged_dir)
    assert merged_tasks.index.name == "task"
    task_map = {str(name): int(merged_tasks.loc[name].task_index) for name in merged_tasks.index}
    assert set(task_map.keys()) == {"pick cube", "push block", "stack cube"}
    assert sorted(task_map.values()) == [0, 1, 2]

    merged_ds = LeRobotDataset("local/merged", root=merged_dir, video_backend="pyav")
    assert merged_ds.num_episodes == 4
    assert len(merged_ds) == 16

    observed_tasks = []
    for idx in (0, 4, 8, 12):
        sample = merged_ds[idx]
        assert type(sample["task"]) is str
        observed_tasks.append(sample["task"])
    assert observed_tasks == ["pick cube", "push block", "push block", "stack cube"]

    episode_files = sorted((merged_dir / "meta" / "episodes").glob("chunk-*/file-*.parquet"))
    assert episode_files, "Merged dataset has no episode parquet files"
    ep_df = pd.concat([pd.read_parquet(p) for p in episode_files], ignore_index=True)
    task_stat_cols = sorted(c for c in ep_df.columns if c.startswith("stats/task_index/"))
    assert task_stat_cols, "Expected stats/task_index/* columns in merged episode metadata"

    return merged_dir, {
        "num_episodes": merged_ds.num_episodes,
        "num_frames": len(merged_ds),
        "task_mapping": task_map,
        "episode_start_tasks": observed_tasks,
        "task_stat_columns": task_stat_cols,
    }


def _check_episode_stats_unpacking(tmp_root: Path) -> dict[str, Any]:
    src_dir = tmp_root / "tools_src"
    deleted_dir = tmp_root / "tools_deleted"
    split_dir = tmp_root / "tools_split"

    _create_dataset(
        src_dir,
        "local/tools-src",
        ["task zero", "task one", "task two"],
        frames_per_episode=4,
    )
    src_ds = LeRobotDataset("local/tools-src", root=src_dir, video_backend="pyav")

    ep_with_stats = dataset_tools._load_episode_with_stats(src_ds, 0)
    raw_video_mean = ep_with_stats[f"stats/{_VIDEO_KEY}/mean"]
    assert isinstance(raw_video_mean, np.ndarray), f"Expected ndarray stats, got {type(raw_video_mean)!r}"
    assert len(raw_video_mean) == 3, f"Unexpected raw video stats channel count: {len(raw_video_mean)}"

    after_delete = dataset_tools.delete_episodes(
        src_ds,
        episode_indices=[1],
        output_dir=deleted_dir,
        repo_id="local/tools-deleted",
    )
    assert after_delete.num_episodes == 2
    assert len(after_delete) == 8
    deleted_video_mean = np.asarray(after_delete.meta.stats[_VIDEO_KEY]["mean"])
    assert deleted_video_mean.dtype != object, f"Object dtype leaked after delete_episodes: {deleted_video_mean.dtype}"
    assert deleted_video_mean.shape == (3, 1, 1), f"Unexpected deleted stats shape: {deleted_video_mean.shape}"

    splits = dataset_tools.split_dataset(
        src_ds,
        splits={"train": [0, 2], "val": [1]},
        output_dir=split_dir,
    )
    assert splits["train"].num_episodes == 2
    assert splits["val"].num_episodes == 1
    train_video_mean = np.asarray(splits["train"].meta.stats[_VIDEO_KEY]["mean"])
    assert train_video_mean.dtype != object, f"Object dtype leaked after split_dataset: {train_video_mean.dtype}"
    assert train_video_mean.shape == (3, 1, 1), f"Unexpected split stats shape: {train_video_mean.shape}"

    return {
        "raw_video_mean_type": type(raw_video_mean).__name__,
        "raw_video_mean_dtype": str(raw_video_mean.dtype),
        "raw_video_mean_len": len(raw_video_mean),
        "deleted_num_episodes": after_delete.num_episodes,
        "deleted_video_mean_shape": list(deleted_video_mean.shape),
        "deleted_video_mean_dtype": str(deleted_video_mean.dtype),
        "split_counts": {k: v.num_episodes for k, v in sorted(splits.items())},
        "train_video_mean_shape": list(train_video_mean.shape),
        "train_video_mean_dtype": str(train_video_mean.dtype),
    }


def _check_batched_video_metadata_merge(tmp_root: Path, *, check_torchcodec: bool) -> dict[str, Any]:
    batched_dir = tmp_root / "batched_video"
    # Replays the pandas/pyarrow merge sequence from
    # DatasetWriter._batch_save_episode_video (convert_dtypes(dtype_backend="pyarrow")
    # + combine_first + to_parquet) against a real finalized 2-episode metadata
    # parquet, then reloads it through LeRobotDataset. The upstream method is not
    # invoked: in lerobot 0.6.1 it fails on a fresh dataset before reaching pandas
    # (meta.episodes is unloaded, and _save_episode_video expects video columns
    # that batched recording has not written yet). Video encoding and file
    # placement are therefore not covered here.
    dataset = LeRobotDataset.create(
        repo_id="local/batched-video",
        fps=_FPS,
        features=_FEATURES,
        root=batched_dir,
        robot_type="synthetic-runtime-check",
        use_videos=True,
        video_backend="pyav",
        batch_encoding_size=1,
        metadata_buffer_size=10,
    )
    for ep_idx, task in enumerate(["batch ep 0", "batch ep 1"]):
        for frame_idx in range(4):
            dataset.add_frame(_make_frame(ep_idx, frame_idx, task))
        dataset.save_episode()
    dataset.finalize()

    ep_parquet = batched_dir / "meta" / "episodes" / "chunk-000" / "file-000.parquet"
    ep_df = pd.read_parquet(ep_parquet)
    video_cols = [
        f"videos/{_VIDEO_KEY}/chunk_index",
        f"videos/{_VIDEO_KEY}/file_index",
        f"videos/{_VIDEO_KEY}/from_timestamp",
        f"videos/{_VIDEO_KEY}/to_timestamp",
    ]
    orig_ep1_meta = {col: ep_df.loc[1, col] for col in video_cols}
    # Clear episode 1's video metadata columns and merge them back through the
    # same pandas/pyarrow call sequence as DatasetWriter._batch_save_episode_video.
    cleared_df = ep_df.copy()
    for col in video_cols:
        cleared_df[col] = cleared_df[col].astype("object")
        cleared_df.loc[1, col] = None
    cleared_df.to_parquet(ep_parquet)

    reloaded_ep_df = pd.read_parquet(ep_parquet)
    video_ep_df = pd.DataFrame(orig_ep1_meta, index=[1]).convert_dtypes(dtype_backend="pyarrow")
    merged_ep_df = reloaded_ep_df.combine_first(video_ep_df)
    merged_ep_df.to_parquet(ep_parquet)

    # Also test introducing brand-new video metadata columns via combine_first
    # (the initial batched-encode case where episode_df has no video columns yet).
    no_video_cols_df = ep_df.drop(columns=video_cols)
    ep0_video_df = pd.DataFrame(
        {col: ep_df.loc[0, col] for col in video_cols},
        index=[0],
    ).convert_dtypes(dtype_backend="pyarrow")
    ep1_video_df = pd.DataFrame(orig_ep1_meta, index=[1]).convert_dtypes(dtype_backend="pyarrow")
    rebuilt_df = no_video_cols_df.combine_first(ep0_video_df).combine_first(ep1_video_df)
    rebuilt_df.to_parquet(ep_parquet)

    final_ep_df = pd.read_parquet(ep_parquet)
    for col in video_cols:
        assert col in final_ep_df.columns, f"Missing video metadata column {col}"
        assert final_ep_df[col].isna().sum() == 0, f"Unexpected nulls in {col}"

    backends = ("pyav", "torchcodec") if check_torchcodec else ("pyav",)
    for backend in backends:
        reloaded = LeRobotDataset("local/batched-video", root=batched_dir, video_backend=backend)
        assert reloaded.num_episodes == 2
        assert len(reloaded) == 8
        for index, task in ((0, "batch ep 0"), (7, "batch ep 1")):
            item = reloaded[index]
            assert item[_VIDEO_KEY].shape == (3, _IMG_HEIGHT, _IMG_WIDTH)
            assert type(item["task"]) is str and item["task"] == task

    return {
        "num_episodes": reloaded.num_episodes,
        "num_frames": len(reloaded),
        "video_columns_present": video_cols,
        "from_timestamps": [round(float(x), 4) for x in final_ep_df[f"videos/{_VIDEO_KEY}/from_timestamp"].tolist()],
        "to_timestamps": [round(float(x), 4) for x in final_ep_df[f"videos/{_VIDEO_KEY}/to_timestamp"].tolist()],
    }


def _check_sil_cross_reader_and_parquet_roundtrip(merged_dir: Path, tmp_root: Path) -> dict[str, Any]:
    task_descriptions, episode_tasks, episode_records = _load_task_metadata(str(merged_dir))
    assert set(task_descriptions.values()) == {"pick cube", "push block", "stack cube"}
    assert all(type(v) is str for v in task_descriptions.values())
    assert episode_tasks == {
        0: "pick cube",
        1: "push block",
        2: "push block",
        3: "stack cube",
    }
    assert sorted(episode_records.keys()) == [0, 1, 2, 3]

    tasks_table = pq.read_table(merged_dir / "meta" / "tasks.parquet")
    data_files = sorted((merged_dir / "data").glob("chunk-*/file-*.parquet"))
    assert data_files, "Merged dataset has no data parquet files"
    data_table = pq.read_table(data_files[0])
    assert tasks_table.num_rows == 3
    assert data_table.num_rows == 16

    # Parquet round-trip through the upstream aggregate write helper with pandas 3
    # default string dtype. Arrow zero-copies pandas numeric buffers here on both
    # pandas 2 and 3, so this does not assert in-memory isolation; upstream converts
    # and writes without mutating in between.
    src_df = pd.DataFrame(
        {
            "episode_index": [0, 0, 1],
            "frame_index": [0, 1, 0],
            "value": [1.5, 2.5, 3.5],
            "label": ["a", "b", "c"],
        }
    )
    roundtrip_path = tmp_root / "parquet_roundtrip.parquet"
    io_utils.to_parquet_one_row_group_per_episode(src_df, roundtrip_path)
    roundtrip_file = pq.ParquetFile(roundtrip_path)
    assert roundtrip_file.num_row_groups == 2, f"Expected one row group per episode: {roundtrip_file.num_row_groups}"
    read_back = roundtrip_file.read().to_pydict()
    assert read_back["value"] == [1.5, 2.5, 3.5]
    assert read_back["label"] == ["a", "b", "c"]
    assert all(type(v) is str for v in read_back["label"])

    return {
        "sil_task_descriptions": {str(k): v for k, v in sorted(task_descriptions.items())},
        "sil_episode_tasks": {str(k): v for k, v in sorted(episode_tasks.items())},
        "tasks_rows": tasks_table.num_rows,
        "data_rows": data_table.num_rows,
        "parquet_roundtrip_values": read_back["value"],
        "parquet_roundtrip_row_groups": roundtrip_file.num_row_groups,
    }


def run_all_checks(
    write_tasks_out: Path | None = None,
    cross_read_tasks: Path | None = None,
    *,
    check_torchcodec: bool = False,
) -> dict[str, Any]:
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="lerobot-dataset-runtime-") as tmp_str:
        tmp_root = Path(tmp_str)
        tasks_reader_res = _check_tasks_parquet_and_reader(tmp_root)
        incremental_res = _check_incremental_task_insertion(tmp_root)
        merged_dir, merge_res = _check_multi_dataset_merge(tmp_root)
        stats_res = _check_episode_stats_unpacking(tmp_root)
        batched_res = _check_batched_video_metadata_merge(tmp_root, check_torchcodec=check_torchcodec)
        sil_res = _check_sil_cross_reader_and_parquet_roundtrip(merged_dir, tmp_root)

        if write_tasks_out is not None:
            write_tasks_out.mkdir(parents=True, exist_ok=True)
            tasks_df = pd.DataFrame({"task_index": [0, 1]}, index=pd.Index(["alpha task", "beta task"], name="task"))
            io_utils.write_tasks(tasks_df, write_tasks_out)

        cross_res = None
        if cross_read_tasks is not None:
            cross_df = io_utils.load_tasks(cross_read_tasks)
            assert cross_df.index.name == "task"
            cross_names = [cross_df.iloc[i].name for i in range(len(cross_df))]
            assert all(type(n) is str for n in cross_names)
            cross_map = {str(n): int(cross_df.loc[n].task_index) for n in cross_names}
            assert cross_map == {"alpha task": 0, "beta task": 1}
            cross_res = {"index_name": cross_df.index.name, "task_mapping": cross_map}

    elapsed_s = round(time.monotonic() - start, 3)
    return {
        "versions": {
            "python": sys.version.split()[0],
            "pandas": pd.__version__,
            "lerobot": lerobot.__version__,
            "datasets": datasets.__version__,
            "pyarrow": pa.__version__,
            "numpy": np.__version__,
            "av": av.__version__,
            "torch": torch.__version__,
        },
        "elapsed_s": elapsed_s,
        "checks": {
            "tasks_parquet_and_reader": tasks_reader_res,
            "incremental_task_insertion": incremental_res,
            "multi_dataset_merge": merge_res,
            "episode_stats_unpacking": stats_res,
            "batched_video_metadata_merge": batched_res,
            "sil_cross_reader_and_parquet_roundtrip": sil_res,
        },
        "cross_read_tasks": cross_res,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate LeRobot dataset runtime and Parquet/SIL compatibility.")
    parser.add_argument(
        "--check-torchcodec",
        action="store_true",
        help="Also decode the first and last frames with TorchCodec in the VLA runtime image.",
    )
    parser.add_argument("--dump-summary", type=Path, default=None, help="Write JSON check summary to this path.")
    parser.add_argument(
        "--write-tasks-out",
        type=Path,
        default=None,
        help="Write a pandas-created meta/tasks.parquet under this directory for cross-version read checks.",
    )
    parser.add_argument(
        "--cross-read-tasks",
        type=Path,
        default=None,
        help="Read a meta/tasks.parquet written by another pandas version and verify parity.",
    )
    args = parser.parse_args(argv)
    summary = run_all_checks(
        write_tasks_out=args.write_tasks_out,
        cross_read_tasks=args.cross_read_tasks,
        check_torchcodec=args.check_torchcodec,
    )
    if args.check_torchcodec:
        summary["versions"]["torchcodec"] = version("torchcodec")
        print(f"TorchCodec video decode passed (torchcodec={summary['versions']['torchcodec']})")
    if args.dump_summary is not None:
        args.dump_summary.parent.mkdir(parents=True, exist_ok=True)
        args.dump_summary.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        f"LeRobot dataset runtime check passed "
        f"(pandas={summary['versions']['pandas']}, lerobot={summary['versions']['lerobot']}, "
        f"elapsed={summary['elapsed_s']}s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
