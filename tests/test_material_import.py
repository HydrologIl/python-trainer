from __future__ import annotations

import unittest
from io import BytesIO

from docx import Document
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from learning_app.domain import CourseImportModuleDraft
from learning_app.material_import import (
    extract_source,
    source_from_text,
    split_sources,
)
from learning_app.repository import LearningRepository


class MaterialExtractionTests(unittest.TestCase):
    def test_markdown_headings_become_sections(self) -> None:
        source = extract_source(
            "dbt.md",
            "# Введение\nЗачем нужен dbt.\n\n## Тесты\nunique и not_null.".encode(),
        )

        sections = split_sources([source])

        self.assertEqual([section.title for section in sections], ["Введение", "Тесты"])
        self.assertIn("unique", sections[1].content)

    def test_subtitles_are_cleaned(self) -> None:
        source = extract_source(
            "lesson.srt",
            (
                "1\n00:00:01,000 --> 00:00:03,000\nПервая строка\n\n"
                "2\n00:00:03,500 --> 00:00:05,000\nВторая строка\n"
            ).encode(),
        )

        self.assertEqual(source.content, "Первая строка\nВторая строка")

    def test_same_text_has_stable_hash(self) -> None:
        first = source_from_text("Первый заголовок", "Один и тот же текст")
        second = source_from_text("Другой заголовок", "Один и тот же текст")

        self.assertEqual(first.content_hash, second.content_hash)
        self.assertEqual(first.source_id, second.source_id)

    def test_docx_heading_is_preserved_for_sectioning(self) -> None:
        document = Document()
        document.add_heading("Источники", level=1)
        document.add_paragraph("Источник объявляется в YAML.")
        buffer = BytesIO()
        document.save(buffer)

        source = extract_source("lesson.docx", buffer.getvalue())
        sections = split_sources([source])

        self.assertEqual(len(sections), 1)
        self.assertEqual(sections[0].title, "Источники")
        self.assertIn("объявляется", sections[0].content)


class MaterialImportRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine(
            "sqlite://",
            future=True,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.repository = LearningRepository(engine=engine)
        self.repository.create_schema()
        self.course = self.repository.create_course("dbt")

    def test_import_creates_module_materials_and_skips_exact_repeat(self) -> None:
        source = source_from_text(
            "Конспект",
            "# Модели\nМодели описываются SQL.\n\n# Тесты\nЕсть unique и not_null.",
        )
        sections = split_sources([source])
        module = CourseImportModuleDraft(
            client_id="dbt_basics",
            title="Основы dbt",
            section_ids=[section.section_id for section in sections],
        )

        first = self.repository.commit_course_import(
            self.course.id,
            [source],
            sections,
            [module],
        )
        status = self.repository.get_source_import_status(self.course.id, [source])
        self.assertTrue(status[source.source_id]["exact_duplicate"])
        duplicate_module = module.model_copy(
            update={"client_id": "duplicate", "title": "Не должен создаться"}
        )
        second = self.repository.commit_course_import(
            self.course.id,
            [source],
            sections,
            [duplicate_module],
        )

        modules = self.repository.list_modules(self.course.id)
        self.assertEqual(first.created_modules, 1)
        self.assertEqual(first.created_materials, 2)
        self.assertEqual(second.created_modules, 0)
        self.assertEqual(second.created_materials, 0)
        self.assertEqual(second.skipped_sections, 2)
        self.assertEqual(len(modules), 1)
        self.assertEqual(len(self.repository.list_materials(modules[0].id)), 2)

    def test_changed_file_can_replace_previous_materials(self) -> None:
        first_source = extract_source("notes.md", b"# Old\nOld text")
        first_sections = split_sources([first_source])
        first_module = CourseImportModuleDraft(
            client_id="notes",
            title="Notes",
            section_ids=[section.section_id for section in first_sections],
        )
        self.repository.commit_course_import(
            self.course.id,
            [first_source],
            first_sections,
            [first_module],
        )

        second_source = extract_source("notes.md", b"# New\nNew text")
        status = self.repository.get_source_import_status(self.course.id, [second_source])
        self.assertTrue(status[second_source.source_id]["same_name_changed"])
        second_sections = split_sources([second_source])
        second_module = CourseImportModuleDraft(
            client_id="notes",
            title="Notes",
            section_ids=[section.section_id for section in second_sections],
        )
        result = self.repository.commit_course_import(
            self.course.id,
            [second_source],
            second_sections,
            [second_module],
            {second_source.source_id: "replace"},
        )

        module = self.repository.list_modules(self.course.id)[0]
        materials = self.repository.list_materials(module.id)
        self.assertEqual(result.replaced_sources, 1)
        self.assertEqual([material.title for material in materials], ["New"])


if __name__ == "__main__":
    unittest.main()
