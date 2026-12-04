from jupyter_server.auth.authorizer import Authorizer


class ReadOnly(Authorizer):
    def is_authorized(self,handler,user,action,resource):
        # Read Notebook/files only. Even authenticated browser users cannot
        # open a Kernel WebSocket, execute, save, upload, rename or delete.
        return action=='read' and resource not in {'kernels','sessions','terminals'}
