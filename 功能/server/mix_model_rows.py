"""Coordinate short, independently recoverable text-model calls for portrait mixing."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from server.generator import GenerationError, is_retryable_text_batch_error


ROWS_PER_CALL = 2
MAX_PARALLEL_CALLS = 2


def resolve_mix_rows(rows, request, finish):
    """Keep global row IDs and only retry the rows affected by a technical failure."""
    def resolve(chunk):
        try:
            result, record = request(chunk)
            if not isinstance(result.get("items"), list):
                raise GenerationError("文本模型没有返回逐条结果", status=502, details=record)
        except GenerationError as error:
            return {}, {row["index"]: error for row in chunk}

        replies = defaultdict(list)
        for item in result["items"]:
            if isinstance(item, dict) and type(item.get("index")) is int:
                replies[item["index"]].append(item)
        accepted, failed = {}, {}
        for row in chunk:
            index = row["index"]
            try:
                if len(replies[index]) != 1:
                    raise GenerationError("模型回复缺失或方案编号重复", status=502, details=record)
                accepted[index] = finish(index, replies[index][0], record)
            except GenerationError as error:
                failed[index] = error
        return accepted, failed

    def resolve_with_retry(chunk):
        accepted, failed = resolve(chunk)
        for row in chunk:
            index = row["index"]
            error = failed.get(index)
            if error and is_retryable_text_batch_error(error):
                recovered, remaining = resolve([row])
                accepted.update(recovered)
                del failed[index]
                failed.update(remaining)
        return accepted, failed

    chunks = [rows[pos:pos + ROWS_PER_CALL] for pos in range(0, len(rows), ROWS_PER_CALL)]
    if len(chunks) == 1:
        return resolve_with_retry(chunks[0])
    accepted, failed = {}, {}
    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_CALLS) as pool:
        for values, errors in pool.map(resolve_with_retry, chunks):
            accepted.update(values)
            failed.update(errors)
    return accepted, failed
