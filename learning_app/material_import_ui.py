from __future__ import annotations

from typing import Any, Callable

import streamlit as st

from learning_app.domain import (
    CourseImportModuleDraft,
    CourseImportPlan,
    ImportedSection,
    ImportedSource,
)
from learning_app.material_import import (
    MaterialImportError,
    SUPPORTED_EXTENSIONS,
    extract_source,
    revise_source,
    source_from_text,
    split_sources,
)
from learning_app.repository import LearningRepository
from learning_app.services import LearningService


def _draft_key(course_id: str) -> str:
    return f"course_material_import_draft_{course_id}"


def _plan_key(course_id: str) -> str:
    return f"course_material_import_plan_{course_id}"


def _result_key(course_id: str) -> str:
    return f"course_material_import_result_{course_id}"


def _rebuild_draft(
    repository: LearningRepository,
    course_id: str,
    draft: dict[str, Any],
    sources: list[ImportedSource],
) -> dict[str, Any]:
    sections = split_sources(sources)
    return {
        **draft,
        "sources": [source.model_dump(mode="json") for source in sources],
        "sections": [section.model_dump(mode="json") for section in sections],
        "statuses": repository.get_source_import_status(course_id, sources),
    }


def _source_actions(
    course_id: str,
    sources: list[ImportedSource],
    statuses: dict[str, dict[str, Any]],
) -> dict[str, str]:
    actions: dict[str, str] = {}
    has_known_sources = any(
        status.get("exact_duplicate") or status.get("same_name_changed")
        for status in statuses.values()
    )
    if has_known_sources:
        st.markdown("**Как поступить с уже знакомыми файлами**")
    for source in sources:
        status = statuses.get(source.source_id, {})
        if status.get("exact_duplicate"):
            import_missing = st.checkbox(
                f"{source.original_name}: проверить и добавить только отсутствующие разделы",
                value=False,
                key=f"import_exact_{course_id}_{source.source_id}",
            )
            actions[source.source_id] = "add" if import_missing else "skip"
        elif status.get("same_name_changed"):
            choice = st.radio(
                f"{source.original_name} уже импортировался, но содержимое изменилось",
                ("replace", "add", "skip"),
                format_func=lambda value: {
                    "replace": "Заменить прежнюю версию",
                    "add": "Добавить как отдельный материал",
                    "skip": "Пропустить файл",
                }[value],
                horizontal=True,
                key=f"import_changed_{course_id}_{source.source_id}",
            )
            actions[source.source_id] = choice
        else:
            actions[source.source_id] = "add"
    return actions


def _single_module_plan(
    module: Any,
    sections: list[ImportedSection],
) -> CourseImportPlan:
    return CourseImportPlan(
        summary=f"Все материалы будут добавлены в модуль «{module.title}».",
        modules=[
            CourseImportModuleDraft(
                client_id="selected_module",
                title=module.title,
                description=module.description,
                existing_module_id=module.id,
                section_ids=[section.section_id for section in sections],
            )
        ],
    )


def _render_plan_editor(
    course_id: str,
    plan: CourseImportPlan,
    sections: list[ImportedSection],
    existing_modules: list[Any],
) -> tuple[list[CourseImportModuleDraft], list[ImportedSection]]:
    if plan.summary:
        st.info(plan.summary)
    for warning in plan.warnings:
        st.warning(warning)

    module_titles: dict[str, str] = {}
    module_values: dict[str, dict[str, str | None]] = {}
    existing_options = ["__new__"] + [module.id for module in existing_modules]
    existing_by_id = {module.id: module for module in existing_modules}

    st.markdown("**Предложенные модули**")
    for index, module in enumerate(plan.modules, start=1):
        with st.container(border=True):
            title = st.text_input(
                f"Модуль {index}",
                value=module.title,
                key=f"import_module_title_{course_id}_{module.client_id}",
            )
            description = st.text_area(
                "Описание и границы",
                value=module.description,
                height=90,
                key=f"import_module_description_{course_id}_{module.client_id}",
            )
            default_target = (
                module.existing_module_id
                if module.existing_module_id in existing_by_id
                else "__new__"
            )
            target = st.selectbox(
                "Куда сохранить",
                existing_options,
                index=existing_options.index(default_target),
                format_func=lambda value: (
                    "Создать новый модуль"
                    if value == "__new__"
                    else f"Дополнить: {existing_by_id[value].title}"
                ),
                key=f"import_module_target_{course_id}_{module.client_id}",
            )
            module_titles[module.client_id] = title.strip() or module.title
            module_values[module.client_id] = {
                "title": title.strip() or module.title,
                "description": description.strip(),
                "existing_module_id": None if target == "__new__" else target,
            }

    assignments: dict[str, str] = {}
    included_sections: list[ImportedSection] = []
    module_ids = list(module_values)
    section_by_id = {section.section_id: section for section in sections}
    default_assignment = {
        section_id: module.client_id
        for module in plan.modules
        for section_id in module.section_ids
    }
    with st.expander("Проверить распределение разделов", expanded=False):
        for section in sections:
            col_include, col_assignment = st.columns([1, 5])
            with col_include:
                include = st.checkbox(
                    "Добавить",
                    value=True,
                    key=f"include_import_section_{course_id}_{section.section_id}",
                )
            with col_assignment:
                default_client_id = default_assignment.get(section.section_id, module_ids[0])
                selected = st.selectbox(
                    f"{section.source_name} · {section.title}",
                    module_ids,
                    index=module_ids.index(default_client_id),
                    format_func=lambda value: module_titles.get(value, value),
                    key=f"assign_import_section_{course_id}_{section.section_id}",
                    disabled=not include,
                )
            if include:
                assignments[section.section_id] = selected
                included_sections.append(section_by_id[section.section_id])

    edited_modules: list[CourseImportModuleDraft] = []
    for client_id, values in module_values.items():
        assigned_ids = [
            section_id
            for section_id, assigned_client_id in assignments.items()
            if assigned_client_id == client_id
        ]
        if not assigned_ids:
            continue
        edited_modules.append(
            CourseImportModuleDraft(
                client_id=client_id,
                title=str(values["title"]),
                description=str(values["description"]),
                existing_module_id=values["existing_module_id"],
                section_ids=assigned_ids,
            )
        )
    return edited_modules, included_sections


def render_material_import(
    repository: LearningRepository,
    course: Any,
    selected_module: Any | None,
    service_factory: Callable[[], LearningService],
) -> None:
    draft_key = _draft_key(course.id)
    plan_key = _plan_key(course.id)
    result_key = _result_key(course.id)

    result = st.session_state.pop(result_key, None)
    if result:
        st.success(
            f"Импорт завершён: создано модулей — {result['created_modules']}, "
            f"материалов — {result['created_materials']}, пропущено разделов — "
            f"{result['skipped_sections']}."
        )
        for warning in result.get("analysis_errors", []):
            st.warning(warning)

    with st.expander(
        "Добавить или импортировать материалы",
        expanded=draft_key in st.session_state,
    ):
        if draft_key not in st.session_state:
            mode_options = ("module", "course") if selected_module is not None else ("course",)
            mode = st.radio(
                "Что импортируем?",
                mode_options,
                format_func=lambda value: (
                    f"Материалы выбранного модуля «{selected_module.title}»"
                    if value == "module"
                    else "Материалы всего курса — AI предложит модули"
                ),
                key=f"material_import_mode_{course.id}",
            )
            extensions = [extension.lstrip(".") for extension in SUPPORTED_EXTENSIONS]
            files = st.file_uploader(
                "Файлы",
                type=extensions,
                accept_multiple_files=True,
                help="Можно выбрать несколько файлов одновременно.",
                key=f"material_import_files_{course.id}",
            )
            st.caption(
                "Поддерживаются PDF с текстовым слоем, Word, Markdown, TXT, "
                "субтитры, Jupyter Notebook, Python, SQL, YAML и JSON. "
                "Размер одного файла — до 20 МБ."
            )
            with st.expander("Или вставить текст"):
                pasted_title = st.text_input(
                    "Название",
                    value="Конспект",
                    key=f"material_import_pasted_title_{course.id}",
                )
                pasted_text = st.text_area(
                    "Текст",
                    height=220,
                    key=f"material_import_pasted_text_{course.id}",
                )
            if st.button("Подготовить и показать", key=f"prepare_import_{course.id}"):
                sources: list[ImportedSource] = []
                errors: list[str] = []
                for uploaded in files or []:
                    try:
                        sources.append(extract_source(uploaded.name, uploaded.getvalue()))
                    except MaterialImportError as exc:
                        errors.append(f"{uploaded.name}: {exc}")
                if pasted_text.strip():
                    try:
                        sources.append(source_from_text(pasted_title, pasted_text))
                    except MaterialImportError as exc:
                        errors.append(str(exc))
                unique_sources = list(
                    {source.content_hash: source for source in sources}.values()
                )
                for error in errors:
                    st.warning(error)
                if not unique_sources:
                    st.warning("Добавьте хотя бы один непустой поддерживаемый файл или текст.")
                else:
                    try:
                        draft = _rebuild_draft(
                            repository,
                            course.id,
                            {
                                "mode": mode,
                                "target_module_id": (
                                    selected_module.id if selected_module is not None else None
                                ),
                            },
                            unique_sources,
                        )
                        st.session_state[draft_key] = draft
                        st.session_state.pop(plan_key, None)
                        st.rerun()
                    except MaterialImportError as exc:
                        st.warning(str(exc))
            return

        draft = st.session_state[draft_key]
        sources = [ImportedSource.model_validate(item) for item in draft["sources"]]
        sections = [ImportedSection.model_validate(item) for item in draft["sections"]]
        statuses = dict(draft.get("statuses", {}))
        st.caption(
            f"Подготовлено файлов: {len(sources)} · разделов: {len(sections)} · "
            f"символов: {sum(len(source.content) for source in sources):,}".replace(",", " ")
        )

        for index, source in enumerate(sources):
            status = statuses.get(source.source_id, {})
            suffix = (
                " · уже импортирован"
                if status.get("exact_duplicate")
                else " · найдена прежняя версия"
                if status.get("same_name_changed")
                else ""
            )
            with st.expander(f"{source.original_name}{suffix}"):
                for warning in source.warnings:
                    st.warning(warning)
                edited_title = st.text_input(
                    "Название материала",
                    value=source.title,
                    key=f"edit_import_source_title_{course.id}_{source.source_id}",
                )
                edited_content = st.text_area(
                    "Извлечённый текст",
                    value=source.content,
                    height=260,
                    key=f"edit_import_source_content_{course.id}_{source.source_id}",
                )
                if st.button(
                    "Применить исправления",
                    key=f"save_import_source_{course.id}_{source.source_id}",
                ):
                    try:
                        updated = revise_source(source, edited_title, edited_content)
                        updated_sources = list(sources)
                        updated_sources[index] = updated
                        st.session_state[draft_key] = _rebuild_draft(
                            repository,
                            course.id,
                            draft,
                            updated_sources,
                        )
                        st.session_state.pop(plan_key, None)
                        st.rerun()
                    except MaterialImportError as exc:
                        st.warning(str(exc))

        col_cancel, col_plan = st.columns([1, 2])
        with col_cancel:
            if st.button("Отменить импорт", key=f"cancel_import_{course.id}"):
                st.session_state.pop(draft_key, None)
                st.session_state.pop(plan_key, None)
                st.rerun()
        with col_plan:
            if draft["mode"] == "course" and plan_key not in st.session_state:
                if st.button(
                    "Предложить структуру курса с AI",
                    type="primary",
                    key=f"plan_course_import_{course.id}",
                ):
                    with st.spinner("AI распределяет материалы по модулям..."):
                        try:
                            plan = service_factory().plan_course_import(course.id, sections)
                            st.session_state[plan_key] = plan.model_dump(mode="json")
                            st.rerun()
                        except Exception as exc:
                            st.error("Не удалось подготовить структуру курса.")
                            st.code(str(exc))

        if draft["mode"] == "module":
            modules = repository.list_modules(course.id)
            target = next(
                (module for module in modules if module.id == draft["target_module_id"]),
                selected_module,
            )
            if target is None:
                st.warning("Выбранный модуль больше не существует. Начните импорт заново.")
                return
            plan = _single_module_plan(target, sections)
        elif plan_key in st.session_state:
            plan = CourseImportPlan.model_validate(st.session_state[plan_key])
            modules = repository.list_modules(course.id)
        else:
            return

        edited_modules, included_sections = _render_plan_editor(
            course.id,
            plan,
            sections,
            modules,
        )
        actions = _source_actions(course.id, sources, statuses)
        analyze_after_import = st.checkbox(
            "После импорта построить или обновить карты знаний",
            value=True,
            key=f"analyze_after_material_import_{course.id}",
        )
        if st.button(
            "Импортировать материалы",
            type="primary",
            disabled=not edited_modules or not included_sections,
            key=f"commit_material_import_{course.id}",
        ):
            with st.spinner("Сохраняем материалы..."):
                try:
                    service = service_factory() if analyze_after_import else None
                    result = repository.commit_course_import(
                        course.id,
                        sources,
                        included_sections,
                        edited_modules,
                        actions,
                    )
                    analysis_errors: list[str] = []
                    if service is not None and result.affected_module_ids:
                        for module_id in result.affected_module_ids:
                            module = repository.get_module(module_id)
                            try:
                                service.analyze_module(module_id)
                            except Exception as exc:
                                title = module.title if module else module_id
                                analysis_errors.append(
                                    f"Материалы модуля «{title}» импортированы, но карта знаний не обновлена: {exc}"
                                )
                    st.session_state[result_key] = {
                        "created_modules": result.created_modules,
                        "created_materials": result.created_materials,
                        "skipped_sections": result.skipped_sections,
                        "analysis_errors": analysis_errors,
                    }
                    st.session_state.pop(draft_key, None)
                    st.session_state.pop(plan_key, None)
                    st.rerun()
                except Exception as exc:
                    st.error("Импорт не завершён. Данные не были сохранены частично.")
                    st.code(str(exc))
