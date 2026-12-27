# Both pinned RTKLIB versions write some buffers outside their server locks.
# Record valid bytes on the writer thread. Never inspect a live buffer from
# Python, and never change the submodule or the layout of RTKLIB structs.
function(binding_source file)
    set(source "${RTKLIB_SRC_DIR}/${file}")
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${source}")
    file(READ "${source}" code)
    if(file STREQUAL "gis.c")
        # The two upstream versions free the coordinates and node, but omit
        # the separately allocated point/polyline/polygon record itself.
        replace_required("free(data);" "free(data->data); free(data);")
    else()
        set(code "extern void pyrtk_publish(const void *, int, const unsigned char *, int);\n${code}")
        # The b34 worker can inline decodefile's nav_t onto its stack. The
        # default macOS pthread stack is too small even for a local file.
        replace_required("#include \"rtklib.h\"" [=[#include "rtklib.h"
#ifndef WIN32
static int binding_start_thread(pthread_t *id, void *(*entry)(void *), void *arg)
{
    pthread_attr_t attr;
    int status = pthread_attr_init(&attr);
    if (status) return status;
    status = pthread_attr_setstacksize(&attr, 8U * 1024U * 1024U);
    if (!status) status = pthread_create(id, &attr, entry, arg);
    pthread_attr_destroy(&attr);
    return status;
}
#endif]=])
        replace_required("pthread_create(&svr->thread,NULL," "binding_start_thread(&svr->thread,")
        replace_required("CreateThread(NULL,0," "CreateThread(NULL,8U*1024U*1024U,")
        replace_required("thread,svr,0,NULL)" "thread,svr,STACK_SIZE_PARAM_IS_A_RESERVATION,NULL)")
        # Do not release the server storage while a worker can still use it.
        replace_required("WaitForSingleObject(svr->thread,10000);" "WaitForSingleObject(svr->thread,INFINITE);")
        if(file STREQUAL "streamsvr.c")
            replace_required("strwrite(svr->strlog,svr->buff,n);"
                "strwrite(svr->strlog,svr->buff,n);
            pyrtk_publish(svr,0,svr->buff,n);")
            replace_required("svr->pbuf[svr->npb++]=svr->buff[i];\n            }"
                "svr->pbuf[svr->npb++]=svr->buff[i];\n            }
            if (i) pyrtk_publish(svr,3,svr->pbuf,svr->npb);")
            replace_required("svr->npb-=n;" "svr->npb-=n; pyrtk_publish(svr,3,svr->pbuf,svr->npb);")
            if(PROJECT_NAME STREQUAL "pyrtklib")
                replace_required("||!*logs[i]" "||!logs[i]||!*logs[i]")
                replace_required("free(svr->buff); free(svr->pbuf);"
                    "free(svr->buff); free(svr->pbuf); svr->buff=svr->pbuf=NULL;")
            endif()
        else()
            # A stop immediately after start must not be lost to a late worker.
            replace_required("svr->state=1;" "")
            replace_required("/* create rtk server thread */"
                "/* create rtk server thread */\n    svr->state=1;")
            replace_required("sprintf(errmsg,\"thread create error"
                "svr->state=0; sprintf(errmsg,\"thread create error")
            replace_required("svr->nb[i]+=n;" "svr->nb[i]+=n; pyrtk_publish(svr,i,svr->buff[i],svr->nb[i]);")
            replace_required("svr->nb[index]=0;" "svr->nb[index]=0; pyrtk_publish(svr,index,NULL,0);")
            replace_required("svr->npb[i]+=n;" "svr->npb[i]+=n; if (n>0) pyrtk_publish(svr,3+i,svr->pbuf[i],svr->npb[i]);")
            replace_required("svr->nsb[index]+=n;" "svr->nsb[index]+=n; if (n>0) pyrtk_publish(svr,6+index,svr->sbuf[index],svr->nsb[index]);")
        endif()
    endif()
    set(output "${CMAKE_CURRENT_BINARY_DIR}/binding_${file}")
    file(GENERATE OUTPUT "${output}" CONTENT "${code}")
    list(REMOVE_ITEM RTK_SRCS "${source}")
    list(APPEND RTK_SRCS "${output}")
    set(RTK_SRCS "${RTK_SRCS}" PARENT_SCOPE)
endfunction()

function(replace_required needle replacement)
    string(FIND "${code}" "${needle}" pos)
    if(pos EQUAL -1)
        message(FATAL_ERROR "Review RTKLIB binding adapter for ${file}: ${needle}")
    endif()
    string(REPLACE "${needle}" "${replacement}" code "${code}")
    set(code "${code}" PARENT_SCOPE)
endfunction()

binding_source(streamsvr.c)
binding_source(rtksvr.c)
binding_source(gis.c)
