"""Native handlers: commands whose implementation is called directly.

A handler takes ``(spec, rest, invocation)`` and returns an exit code. Handlers
are used where the CLI owns the argument shape or the result envelope; every
other command reaches a kit module through a ``Delegate``.
"""
from __future__ import annotations


def net_status(spec, rest, inv) -> int:
    """CE Network status, with schema-v1 JSON when requested."""
    from . import model, net_report as report

    network, ctx, conds, owner = report.gather('--deep' in rest)
    code = report.worst_exit(network)
    data = report.payload(network, ctx, conds, owner)

    if '--json' not in rest:
        from .style import stdout
        print(report.render(network, ctx, conds, owner, stdout()))
        return code

    status_name = {0: model.OK, 1: model.WARN, 2: model.FAIL}.get(code, model.FAIL)
    print(model.dumps(model.envelope(model.Result(status=status_name, data=data), 'status')))
    return code


def host_update(spec, rest, inv) -> int:
    """`update plan|apply`. Carries the installed-versus-checkout handover.

    `cli.KIT` is the directory of the entry point actually running, which is what
    decides whether this process installs or hands over to the reviewed checkout.

    The verb goes through untranslated. A second name for `apply` inside the
    updater is what let a handover exec a command line this surface cannot parse.
    """
    import ce_kit
    from .cli import KIT
    return ce_kit.update_main([spec.path[-1], *rest], here=KIT)


def host_update_status(spec, rest, inv) -> int:
    import ce_kit
    from .cli import KIT
    return ce_kit.status_main(rest, here=KIT, role=inv.role)


def host_update_pins(spec, rest, inv) -> int:
    import ce_pins
    return ce_pins.main(rest)


def host_update_integrity(spec, rest, inv) -> int:
    import ce_kit
    return ce_kit.integrity_main(rest)


def projects_check(spec, rest, inv) -> int:
    import ce_projects
    return ce_projects.audit_main(rest)


def tasks(spec, rest, inv) -> int:
    import ce_worktree
    return ce_worktree.main([spec.path[-1], *rest])


def roles(spec, rest, inv) -> int:
    import ce_roles_thin as ce_roles
    return ce_roles.main([spec.path[-1], *rest])


def roles_report(spec, rest, inv) -> int:
    import ce_seat_report
    return ce_seat_report.main(rest)


def roles_temporary(spec, rest, inv) -> int:
    import ce_seat_report
    return ce_seat_report.temporary_main(rest)


def board(spec, rest, inv) -> int:
    from ce_work import board                  # build, step and note: the Workboard's data (#362)
    return board.main([*spec.path[2:], *rest])


def operation(spec, rest, inv) -> int:
    import ce_operation_cli
    return ce_operation_cli.main([spec.path[-1], *rest])


def wake(spec, rest, inv) -> int:
    import ce_operation_cli
    return ce_operation_cli.wake_main(rest)


def start_ready(spec, rest, inv) -> int:
    import ce_start_ready
    return ce_start_ready.main(rest)


def resume_stopped(spec, rest, inv) -> int:
    import ce_resume_stopped
    return ce_resume_stopped.main(rest)


def coordinators_resume_all(spec, rest, inv) -> int:
    import ce_resume_stopped
    return ce_resume_stopped.resume_all_main(rest)


def owner_requests(spec, rest, inv) -> int:
    import ce_owner_request_cli
    return ce_owner_request_cli.main([spec.path[-1], *rest])


def work_result(spec, rest, inv) -> int:
    import ce_telegram_results
    return ce_telegram_results.record_result_cli(rest)


def host_disk(spec, rest, inv) -> int:
    import ce_system
    return ce_system.home_main(rest)


def host_limits(spec, rest, inv) -> int:
    import ce_system
    return ce_system.resources_main(rest)


def host_check(spec, rest, inv) -> int:
    import ce_doctor
    return ce_doctor.main(rest)


def agents(spec, rest, inv) -> int:
    import ce_agent
    return ce_agent.main([spec.path[-1], *rest])


def preview(spec, rest, inv) -> int:
    import ce_preview
    return ce_preview.deploy_main([spec.path[-1], *rest])


def preview_local(spec, rest, inv) -> int:
    import ce_preview
    return ce_preview.local_main(rest)


def host_db(spec, rest, inv) -> int:
    import ce_database
    return ce_database.main(rest)
