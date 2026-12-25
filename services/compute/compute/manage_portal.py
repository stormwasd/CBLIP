"""Create or reset a super administrator from an authorized service console."""
import argparse
import getpass
import re

from .models import PortalAccount
from .portal_accounts import USERNAME_PATTERN, password_fields, revoke_sessions
from .settings import Settings


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('username')
    args=parser.parse_args()
    if not re.fullmatch(USERNAME_PATTERN,args.username):
        parser.error('Use 2–31 lowercase letters, digits or hyphens, starting with a letter')
    password=getpass.getpass('Administrator password: ')
    if not 12<=len(password)<=256 or password!=getpass.getpass('Confirm password: '):
        parser.error('Passwords must match and contain 12–256 characters')
    credentials=password_fields(password)
    settings=Settings()
    with settings.session() as session,session.begin():
        settings.assert_registration(session)
        account=session.get(PortalAccount,args.username,with_for_update=True)
        if account and not account.administrator:
            parser.error('Choose a dedicated administrator username')
        if not account:
            session.add(PortalAccount(username=args.username,subject='admin:'+args.username,
                        enabled=True,administrator=True,projects={},**credentials))
        else:
            account.salt=credentials['salt']
            account.password_hash=credentials['password_hash']
            account.enabled=True
            revoke_sessions(session,args.username)
    print('Administrator ready')


if __name__=='__main__':
    main()
