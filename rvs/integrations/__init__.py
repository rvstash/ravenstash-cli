"""Adapters that let third-party tools route work through ``rvs``.

The modules here only read command text and local, non-secret state. They
never call the network, read a credential, or unlock a store.
"""
