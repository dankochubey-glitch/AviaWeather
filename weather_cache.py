"""Small bounded in-memory cache for hourly API responses."""
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

_cache=OrderedDict()
_lock=threading.Lock()
_pool=ThreadPoolExecutor(max_workers=3,thread_name_prefix="meteo")
TTL=600
MAX_ITEMS=96

def get_json(params, request):
    key=tuple(sorted(params.items()))
    with _lock:
        item=_cache.get(key)
        if item and time.monotonic()-item[0]<TTL:
            _cache.move_to_end(key)
            return item[1]
    result=request(params).json()
    if not isinstance(result,(dict,list)) or (isinstance(result,dict) and result.get("error")):
        return result
    with _lock:
        _cache[key]=(time.monotonic(),result)
        _cache.move_to_end(key)
        while len(_cache)>MAX_ITEMS: _cache.popitem(last=False)
    return result

def get_batches(params_list, request):
    return list(_pool.map(lambda p:get_json(p,request),params_list))
