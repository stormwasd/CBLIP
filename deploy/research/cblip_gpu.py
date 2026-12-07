"""Small reproducible CUDA Driver API numerical example; no CPU fallback."""
import ctypes as C
import time


PTX=r'''.version 8.0
.target sm_52
.address_size 64
.visible .entry vector_add(.param .u64 pa, .param .u64 pb, .param .u64 pc, .param .u32 pn) {
 .reg .pred p; .reg .b32 i,ct,nt,tid,n; .reg .b64 a,b,c,off,aa,bb,cc; .reg .f32 x,y,z;
 ld.param.u64 a,[pa]; ld.param.u64 b,[pb]; ld.param.u64 c,[pc]; ld.param.u32 n,[pn];
 mov.u32 ct,%ctaid.x; mov.u32 nt,%ntid.x; mov.u32 tid,%tid.x; mad.lo.u32 i,ct,nt,tid;
 setp.ge.u32 p,i,n; @p bra done; mul.wide.u32 off,i,4;
 add.u64 aa,a,off; add.u64 bb,b,off; add.u64 cc,c,off;
 ld.global.f32 x,[aa]; ld.global.f32 y,[bb]; add.f32 z,x,y; st.global.f32 [cc],z;
 done: ret;
}'''


def vector_add(size=16384):
    if not isinstance(size,int) or not 1<=size<=1048576:raise ValueError('Demo size must be 1..1048576')
    cuda=C.CDLL('libcuda.so.1');ctx=C.c_void_p();module=C.c_void_p();ptrs=[]
    def checked(name,*args):
        code=getattr(cuda,name)(*args)
        if code:raise RuntimeError(name+' returned CUDA error '+str(code))
    checked('cuInit',0);device=C.c_int();checked('cuDeviceGet',C.byref(device),0)
    name=C.create_string_buffer(256);checked('cuDeviceGetName',name,256,device)
    checked('cuCtxCreate_v2',C.byref(ctx),0,device)
    started=time.perf_counter()
    try:
        checked('cuModuleLoadData',C.byref(module),C.c_char_p(PTX.encode()))
        function=C.c_void_p();checked('cuModuleGetFunction',C.byref(function),module,C.c_char_p(b'vector_add'))
        a=(C.c_float*size)(*(i*.25 for i in range(size)));b=(C.c_float*size)(*(i*.5 for i in range(size)));out=(C.c_float*size)()
        for _ in range(3):
            ptr=C.c_uint64();checked('cuMemAlloc_v2',C.byref(ptr),C.c_size_t(C.sizeof(a)));ptrs.append(ptr)
        checked('cuMemcpyHtoD_v2',ptrs[0],C.cast(a,C.c_void_p),C.c_size_t(C.sizeof(a)))
        checked('cuMemcpyHtoD_v2',ptrs[1],C.cast(b,C.c_void_p),C.c_size_t(C.sizeof(b)))
        n=C.c_uint(size);args=(C.c_void_p*4)(*[C.addressof(p) for p in [*ptrs,n]])
        checked('cuLaunchKernel',function,C.c_uint((size+255)//256),C.c_uint(1),C.c_uint(1),C.c_uint(256),C.c_uint(1),C.c_uint(1),0,C.c_void_p(),args,C.c_void_p())
        checked('cuCtxSynchronize')
        checked('cuMemcpyDtoH_v2',C.cast(out,C.c_void_p),ptrs[2],C.c_size_t(C.sizeof(out)))
        error=max(abs(out[i]-(a[i]+b[i])) for i in range(size))
        if error>1e-5:raise AssertionError('GPU numerical mismatch '+str(error))
        return {'device':name.value.decode(),'elements':size,'max_absolute_error':error,'elapsed_ms':round((time.perf_counter()-started)*1000,2),'backend':'CUDA Driver API, compiled PTX, no CPU fallback'}
    finally:
        for ptr in ptrs:cuda.cuMemFree_v2(ptr)
        if module.value:cuda.cuModuleUnload(module)
        if ctx.value:cuda.cuCtxDestroy_v2(ctx)
