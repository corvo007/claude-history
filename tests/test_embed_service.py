import threading
import time
import unittest

import numpy as np

from embed_service import INDEX_SLICE, _Serialized


class SlowEmbedder:
    dim = 3
    call_seconds = 0.05

    def __init__(self):
        self.calls: list[int] = []

    def embed_batch(self, texts):
        self.calls.append(len(texts))
        time.sleep(self.call_seconds)
        return np.array([[len(text), ord(text[0]), 1.0] for text in texts], dtype=np.float32)


class SerializedEmbedderTests(unittest.TestCase):
    def test_index_batches_run_in_slices_and_keep_order(self):
        inner = SlowEmbedder()
        texts = [f"text {i:02d}" * (i + 1) for i in range(3 * INDEX_SLICE + 2)]
        vectors = _Serialized(inner).embed_batch(texts)
        np.testing.assert_array_equal(vectors, inner.embed_batch(texts))
        self.assertTrue(all(size <= INDEX_SLICE for size in inner.calls[:-1]))
        self.assertEqual(_Serialized(inner).embed_batch([]).shape, (0, 3))

    def test_query_waits_for_one_slice_not_the_whole_index_batch(self):
        inner = SlowEmbedder()
        embedder = _Serialized(inner)
        index_done = threading.Event()
        index_texts = ["document"] * (10 * INDEX_SLICE)  # 10 slices, ~0.5 s in total

        def index():
            embedder.embed_batch(index_texts)
            index_done.set()

        worker = threading.Thread(target=index)
        worker.start()
        time.sleep(inner.call_seconds * 1.5)  # mid-way through the second slice
        started = time.perf_counter()
        vector = embedder.embed_query(["query"])
        waited = time.perf_counter() - started
        self.assertFalse(index_done.is_set(), "query should not wait for the rest of the batch")
        worker.join()

        self.assertEqual(vector.shape, (1, 3))
        self.assertLess(waited, inner.call_seconds * 3)


if __name__ == "__main__":
    unittest.main()
