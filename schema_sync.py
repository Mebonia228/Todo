from __future__ import annotations

import argparse
import getpass
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Iterable

import mysql.connector
from mysql.connector import MySQLConnection


def q(identifier: str) -> str:
    """Безопасное экранирование имени БД/таблицы/поля."""
    return "`" + identifier.replace("`", "``") + "`"


def norm(sql: str) -> str:
    return re.sub(r"\s+", " ", sql.strip()).lower()


@dataclass(frozen=True)
class ColumnMeta:
    name: str
    data_type: str
    column_type: str
    nullable: bool
    default: Any
    char_max_length: int | None
    numeric_precision: int | None
    numeric_scale: int | None
    charset: str | None
    collation: str | None
    extra: str
    generation_expression: str | None


@dataclass
class TableDDL:
    create_sql: str
    columns: "OrderedDict[str, str]" = field(default_factory=OrderedDict)
    primary_key: str | None = None
    indexes: dict[str, str] = field(default_factory=dict)
    foreign_keys: dict[str, str] = field(default_factory=dict)
    other_constraints: dict[str, str] = field(default_factory=dict)
    suffix: str = ""


@dataclass
class Action:
    table: str
    kind: str
    sql: str
    safe: bool = True
    note: str = ""


class SchemaSynchronizer:
    """
    Синхронизирует структуру target_db по образцу source_db.

    Принципы безопасности:
    - source_db никогда не изменяется;
    - DROP TABLE / DROP COLUMN не генерируются;
    - перед применением создаётся полная копия затрагиваемых таблиц;
    - потенциально разрушающие ALTER помечаются unsafe и по умолчанию не выполняются;
    - внешние ключи добавляются без FOREIGN_KEY_CHECKS=0, поэтому неверные данные
      приведут к ошибке, а не к "тихому" повреждению.
    """

    INT_RANGES = {
        "tinyint": (-128, 127, 0, 255),
        "smallint": (-32768, 32767, 0, 65535),
        "mediumint": (-8388608, 8388607, 0, 16777215),
        "int": (-2147483648, 2147483647, 0, 4294967295),
        "integer": (-2147483648, 2147483647, 0, 4294967295),
        "bigint": (-9223372036854775808, 9223372036854775807, 0, 18446744073709551615),
    }
    TEXT_CAPACITY = {
        "tinytext": 255,
        "text": 65535,
        "mediumtext": 16777215,
        "longtext": 4294967295,
        "tinyblob": 255,
        "blob": 65535,
        "mediumblob": 16777215,
        "longblob": 4294967295,
    }

    def __init__(
        self,
        source_config: dict[str, Any],
        target_config: dict[str, Any],
        source_db: str,
        target_db: str,
    ) -> None:
        self.source_db = source_db
        self.target_db = target_db
        self.src: MySQLConnection = mysql.connector.connect(
            **source_config, database=source_db
        )
        self.dst: MySQLConnection = mysql.connector.connect(
            **target_config, database=target_db
        )
        self.warnings: list[str] = []

    def close(self) -> None:
        self.src.close()
        self.dst.close()

    def _fetchall(self, conn: MySQLConnection, sql: str, params: tuple = ()) -> list[dict]:
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(sql, params)
            return list(cur.fetchall())
        finally:
            cur.close()

    def _fetchone(self, conn: MySQLConnection, sql: str, params: tuple = ()) -> dict | None:
        rows = self._fetchall(conn, sql, params)
        return rows[0] if rows else None

    def _list_tables(self, conn: MySQLConnection, database: str) -> list[str]:
        rows = self._fetchall(
            conn,
            """
            SELECT TABLE_NAME
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA=%s AND TABLE_TYPE='BASE TABLE'
            ORDER BY TABLE_NAME
            """,
            (database,),
        )
        return [r["TABLE_NAME"] for r in rows]

    def _show_create(self, conn: MySQLConnection, table: str) -> str:
        cur = conn.cursor()
        try:
            cur.execute(f"SHOW CREATE TABLE {q(table)}")
            row = cur.fetchone()
            if not row:
                raise RuntimeError(f"Не удалось получить DDL таблицы {table}")
            return row[1]
        finally:
            cur.close()

    @staticmethod
    def _parse_create(create_sql: str) -> TableDDL:
        result = TableDDL(create_sql=create_sql)
        lines = create_sql.splitlines()
        for raw in lines[1:]:
            item = raw.strip().rstrip(",")
            if not item or item.startswith(")"):
                continue
            if item.startswith("`"):
                m = re.match(r"`((?:``|[^`])+)`\s+(.*)$", item, flags=re.S)
                if m:
                    name = m.group(1).replace("``", "`")
                    result.columns[name] = m.group(2).strip()
                continue
            if item.upper().startswith("PRIMARY KEY"):
                result.primary_key = item
                continue
            if re.match(r"(?i)^(UNIQUE\s+|FULLTEXT\s+|SPATIAL\s+)?KEY\s+", item):
                m = re.search(r"(?i)KEY\s+`((?:``|[^`])+)`", item)
                if m:
                    result.indexes[m.group(1).replace("``", "`")] = item
                continue
            if item.upper().startswith("CONSTRAINT"):
                m = re.match(r"(?i)^CONSTRAINT\s+`((?:``|[^`])+)`\s+(.*)$", item)
                if m:
                    name = m.group(1).replace("``", "`")
                    if "FOREIGN KEY" in m.group(2).upper():
                        result.foreign_keys[name] = item
                    else:
                        result.other_constraints[name] = item

        # Часть после закрывающей скобки: ENGINE, CHARSET, COLLATE и т. п.
        match = re.search(r"\n\)\s*(.*)$", create_sql, flags=re.S)
        result.suffix = match.group(1).strip() if match else ""
        return result

    @staticmethod
    def _create_without_foreign_keys(parsed: TableDDL) -> str:
        lines = parsed.create_sql.splitlines()
        kept: list[str] = []
        for line in lines:
            stripped = line.strip().rstrip(",")
            if stripped.upper().startswith("CONSTRAINT") and "FOREIGN KEY" in stripped.upper():
                continue
            kept.append(line)

        # Нормализуем запятые перед строкой ") ENGINE...".
        for i in range(len(kept) - 1):
            if kept[i + 1].lstrip().startswith(")"):
                kept[i] = kept[i].rstrip().rstrip(",")
            elif i > 0 and not kept[i].rstrip().endswith(","):
                kept[i] = kept[i].rstrip() + ","
        return "\n".join(kept)

    def _column_meta(self, conn: MySQLConnection, database: str, table: str) -> dict[str, ColumnMeta]:
        rows = self._fetchall(
            conn,
            """
            SELECT COLUMN_NAME, DATA_TYPE, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT,
                   CHARACTER_MAXIMUM_LENGTH, NUMERIC_PRECISION, NUMERIC_SCALE,
                   CHARACTER_SET_NAME, COLLATION_NAME, EXTRA, GENERATION_EXPRESSION
            FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s
            ORDER BY ORDINAL_POSITION
            """,
            (database, table),
        )
        out: dict[str, ColumnMeta] = {}
        for r in rows:
            out[r["COLUMN_NAME"]] = ColumnMeta(
                name=r["COLUMN_NAME"],
                data_type=str(r["DATA_TYPE"]).lower(),
                column_type=str(r["COLUMN_TYPE"]).lower(),
                nullable=(r["IS_NULLABLE"] == "YES"),
                default=r["COLUMN_DEFAULT"],
                char_max_length=r["CHARACTER_MAXIMUM_LENGTH"],
                numeric_precision=r["NUMERIC_PRECISION"],
                numeric_scale=r["NUMERIC_SCALE"],
                charset=r["CHARACTER_SET_NAME"],
                collation=r["COLLATION_NAME"],
                extra=str(r["EXTRA"] or "").lower(),
                generation_expression=r["GENERATION_EXPRESSION"],
            )
        return out

    def _row_count(self, table: str) -> int:
        row = self._fetchone(self.dst, f"SELECT COUNT(*) AS c FROM {q(table)}")
        return int(row["c"] if row else 0)

    def _null_count(self, table: str, column: str) -> int:
        row = self._fetchone(
            self.dst,
            f"SELECT COUNT(*) AS c FROM {q(table)} WHERE {q(column)} IS NULL",
        )
        return int(row["c"] if row else 0)

    def _max_length(self, table: str, column: str, binary: bool = False) -> int:
        fn = "OCTET_LENGTH" if binary else "CHAR_LENGTH"
        row = self._fetchone(
            self.dst,
            f"SELECT COALESCE(MAX({fn}({q(column)})), 0) AS m FROM {q(table)}",
        )
        return int(row["m"] if row else 0)

    def _min_max(self, table: str, column: str) -> tuple[Any, Any]:
        row = self._fetchone(
            self.dst,
            f"SELECT MIN({q(column)}) AS mn, MAX({q(column)}) AS mx FROM {q(table)}",
        )
        return (row["mn"], row["mx"]) if row else (None, None)

    @staticmethod
    def _enum_values(column_type: str) -> list[str]:
        # Корректно обрабатывает стандартный вывод enum('a','b''c').
        if not column_type.startswith(("enum(", "set(")):
            return []
        body = column_type[column_type.find("(") + 1 : -1]
        return [m.group(1).replace("''", "'") for m in re.finditer(r"'((?:''|[^'])*)'", body)]

    def _values_fit_type(self, table: str, column: str, src: ColumnMeta, dst: ColumnMeta) -> tuple[bool, str]:
        if src.column_type == dst.column_type:
            return True, "тип данных совпадает"

        string_types = {"char", "varchar", "tinytext", "text", "mediumtext", "longtext"}
        binary_types = {"binary", "varbinary", "tinyblob", "blob", "mediumblob", "longblob"}

        if src.data_type in self.INT_RANGES and dst.data_type in self.INT_RANGES:
            signed_min, signed_max, unsigned_min, unsigned_max = self.INT_RANGES[src.data_type]
            unsigned = "unsigned" in src.column_type
            low, high = (unsigned_min, unsigned_max) if unsigned else (signed_min, signed_max)
            mn, mx = self._min_max(table, column)
            if mn is None:
                return True, "столбец пуст"
            ok = Decimal(str(mn)) >= Decimal(low) and Decimal(str(mx)) <= Decimal(high)
            return ok, f"диапазон данных {mn}..{mx}, допустимо {low}..{high}"

        if src.data_type in string_types and dst.data_type in string_types:
            cap = src.char_max_length or self.TEXT_CAPACITY.get(src.data_type)
            if cap is None:
                return False, "не удалось определить длину строкового типа"
            actual = self._max_length(table, column)
            return actual <= cap, f"максимальная длина {actual}, допустимо {cap}"

        if src.data_type in binary_types and dst.data_type in binary_types:
            cap = src.char_max_length or self.TEXT_CAPACITY.get(src.data_type)
            if cap is None:
                return False, "не удалось определить длину бинарного типа"
            actual = self._max_length(table, column, binary=True)
            return actual <= cap, f"максимальный размер {actual} байт, допустимо {cap}"

        if src.data_type in {"decimal", "numeric"} and dst.data_type in {"decimal", "numeric"}:
            p = int(src.numeric_precision or 0)
            s = int(src.numeric_scale or 0)
            if p <= 0:
                return False, "не удалось определить precision/scale"
            max_abs = Decimal(10) ** (p - s) - (Decimal(10) ** (-s) if s else Decimal(1))
            row = self._fetchone(
                self.dst,
                f"""
                SELECT COUNT(*) AS c
                FROM {q(table)}
                WHERE {q(column)} IS NOT NULL
                  AND (ABS({q(column)}) > %s OR {q(column)} <> ROUND({q(column)}, %s))
                """,
                (str(max_abs), s),
            )
            bad = int(row["c"] if row else 0)
            return bad == 0, f"значений вне DECIMAL({p},{s}): {bad}"

        if src.data_type in {"enum", "set"}:
            allowed = self._enum_values(src.column_type)
            if not allowed:
                return False, "не удалось разобрать ENUM/SET"
            placeholders = ",".join(["%s"] * len(allowed))
            if src.data_type == "enum":
                sql = (
                    f"SELECT COUNT(*) AS c FROM {q(table)} "
                    f"WHERE {q(column)} IS NOT NULL AND {q(column)} NOT IN ({placeholders})"
                )
                row = self._fetchone(self.dst, sql, tuple(allowed))
            else:
                # Для SET проверка сложнее; не рискуем автоматически.
                return False, "автоматическая проверка сужения SET не выполняется"
            bad = int(row["c"] if row else 0)
            return bad == 0, f"значений вне нового ENUM: {bad}"

        # Изменения FLOAT->DOUBLE безопасны по диапазону/точности.
        if dst.data_type == "float" and src.data_type == "double":
            return True, "расширение FLOAT до DOUBLE"

        return False, f"неподдерживаемое автоматическое преобразование {dst.column_type} -> {src.column_type}"

    def _safe_modify(self, table: str, column: str, src: ColumnMeta, dst: ColumnMeta) -> tuple[bool, str]:
        notes: list[str] = []

        if (src.generation_expression or "") != (dst.generation_expression or ""):
            return False, "изменяется выражение вычисляемого столбца"

        if ("auto_increment" in src.extra) != ("auto_increment" in dst.extra):
            return False, "изменяется AUTO_INCREMENT"

        if src.charset != dst.charset:
            return False, f"изменяется кодировка {dst.charset} -> {src.charset}"

        if src.collation != dst.collation:
            return False, f"изменяется сортировка {dst.collation} -> {src.collation}"

        fits, fit_note = self._values_fit_type(table, column, src, dst)
        if not fits:
            return False, fit_note
        notes.append(fit_note)

        if not src.nullable and dst.nullable:
            nulls = self._null_count(table, column)
            if nulls:
                return False, f"нельзя установить NOT NULL: найдено NULL = {nulls}"
            notes.append("NULL-значений нет")

        return True, "; ".join(notes)

    @staticmethod
    def _index_signature(line: str) -> str:
        # Сравниваем индекс без его имени.
        return norm(re.sub(r"(?i)^((?:UNIQUE\s+|FULLTEXT\s+|SPATIAL\s+)?KEY)\s+`(?:``|[^`])+`", r"\1", line))

    @staticmethod
    def _constraint_signature(line: str) -> str:
        return norm(re.sub(r"(?i)^CONSTRAINT\s+`(?:``|[^`])+`\s+", "", line))

    @staticmethod
    def _table_option_signature(suffix: str) -> str:
        # AUTO_INCREMENT зависит от текущих данных и не является различием схемы.
        return norm(re.sub(r"(?i)AUTO_INCREMENT=\d+\s*", "", suffix))

    def build_plan(self) -> list[Action]:
        self.warnings.clear()
        actions: list[Action] = []
        src_tables = self._list_tables(self.src, self.source_db)
        dst_tables = set(self._list_tables(self.dst, self.target_db))
        missing_tables = set(src_tables) - dst_tables

        src_parsed: dict[str, TableDDL] = {}
        dst_parsed: dict[str, TableDDL] = {}

        for table in src_tables:
            src_parsed[table] = self._parse_create(self._show_create(self.src, table))
            if table in dst_tables:
                dst_parsed[table] = self._parse_create(self._show_create(self.dst, table))

        # 1. Таблицы и столбцы.
        for table in src_tables:
            sddl = src_parsed[table]
            if table not in dst_tables:
                actions.append(
                    Action(
                        table=table,
                        kind="create_table",
                        sql=self._create_without_foreign_keys(sddl),
                        note="таблица отсутствует в целевой БД",
                    )
                )
                continue

            dddl = dst_parsed[table]
            smeta = self._column_meta(self.src, self.source_db, table)
            dmeta = self._column_meta(self.dst, self.target_db, table)
            target_cols = set(dddl.columns)
            source_order = list(sddl.columns)

            for pos, col in enumerate(source_order):
                source_def = sddl.columns[col]
                if col not in target_cols:
                    meta = smeta[col]
                    rows = self._row_count(table)
                    exact_def_upper = source_def.upper()
                    can_fill = (
                        rows == 0
                        or meta.nullable
                        or " DEFAULT " in f" {exact_def_upper} "
                        or "AUTO_INCREMENT" in exact_def_upper
                        or "GENERATED" in exact_def_upper
                    )
                    predecessor = next(
                        (source_order[i] for i in range(pos - 1, -1, -1) if source_order[i] in target_cols),
                        None,
                    )
                    position = " FIRST" if predecessor is None else f" AFTER {q(predecessor)}"
                    actions.append(
                        Action(
                            table=table,
                            kind="add_column",
                            sql=f"ALTER TABLE {q(table)} ADD COLUMN {q(col)} {source_def}{position}",
                            safe=can_fill,
                            note=(
                                "новый столбец можно заполнить без потери данных"
                                if can_fill
                                else "в таблице есть строки, а столбец NOT NULL не имеет DEFAULT"
                            ),
                        )
                    )
                    target_cols.add(col)
                else:
                    if norm(source_def) != norm(dddl.columns[col]):
                        safe, note = self._safe_modify(table, col, smeta[col], dmeta[col])
                        actions.append(
                            Action(
                                table=table,
                                kind="modify_column",
                                sql=f"ALTER TABLE {q(table)} MODIFY COLUMN {q(col)} {source_def}",
                                safe=safe,
                                note=note,
                            )
                        )

            extra_columns = [c for c in dddl.columns if c not in sddl.columns]
            if extra_columns:
                self.warnings.append(
                    f"{table}: лишние столбцы не удалены: {', '.join(extra_columns)}"
                )

            if self._table_option_signature(sddl.suffix) != self._table_option_signature(dddl.suffix):
                self.warnings.append(
                    f"{table}: параметры ENGINE/CHARSET/COLLATE отличаются; автоматическое изменение не выполняется"
                )

        extra_tables = sorted(dst_tables - set(src_tables))
        if extra_tables:
            self.warnings.append(
                "Лишние таблицы в целевой БД не удалены: " + ", ".join(extra_tables)
            )

        # 2. Первичные ключи и индексы.
        for table in src_tables:
            sddl = src_parsed[table]
            dddl = dst_parsed.get(table)

            # Если таблица отсутствует в целевой БД, она будет создана одной
            # командой CREATE TABLE. В этой команде уже есть PRIMARY KEY,
            # обычные индексы и CHECK/UNIQUE-ограничения. Поэтому повторно
            # добавлять их через ALTER нельзя: MySQL вернёт ошибку
            # "Multiple primary key defined". Отдельно ниже добавляются
            # только FOREIGN KEY, потому что они специально удаляются из
            # CREATE TABLE и накатываются после создания всех таблиц.
            if table in missing_tables:
                continue

            if sddl.primary_key:
                if dddl is None or dddl.primary_key is None:
                    actions.append(
                        Action(
                            table=table,
                            kind="add_primary_key",
                            sql=f"ALTER TABLE {q(table)} ADD {sddl.primary_key}",
                            note="первичный ключ отсутствует",
                        )
                    )
                elif norm(sddl.primary_key) != norm(dddl.primary_key):
                    self.warnings.append(
                        f"{table}: первичный ключ отличается; DROP/замена автоматически не выполняется"
                    )

            target_index_sigs = (
                {self._index_signature(v) for v in dddl.indexes.values()} if dddl else set()
            )
            target_indexes_by_name = dddl.indexes if dddl else {}
            for name, line in sddl.indexes.items():
                sig = self._index_signature(line)
                if sig in target_index_sigs:
                    continue
                if name in target_indexes_by_name:
                    self.warnings.append(
                        f"{table}: индекс {name} существует, но имеет другое определение; замена не выполнена"
                    )
                    continue
                actions.append(
                    Action(
                        table=table,
                        kind="add_index",
                        sql=f"ALTER TABLE {q(table)} ADD {line}",
                        note="индекс отсутствует",
                    )
                )

        # 3. Внешние ключи и CHECK после таблиц/полей/индексов.
        for table in src_tables:
            sddl = src_parsed[table]
            dddl = dst_parsed.get(table)
            target_fk_sigs = (
                {self._constraint_signature(v) for v in dddl.foreign_keys.values()} if dddl else set()
            )
            target_constraint_names = set(dddl.foreign_keys) if dddl else set()

            for name, line in sddl.foreign_keys.items():
                sig = self._constraint_signature(line)
                if sig in target_fk_sigs:
                    continue
                if name in target_constraint_names:
                    self.warnings.append(
                        f"{table}: ограничение {name} существует с другим определением; замена не выполнена"
                    )
                    continue
                actions.append(
                    Action(
                        table=table,
                        kind="add_foreign_key",
                        sql=f"ALTER TABLE {q(table)} ADD {line}",
                        note="внешний ключ отсутствует",
                    )
                )

            if table in missing_tables:
                continue

            target_other_sigs = (
                {self._constraint_signature(v) for v in dddl.other_constraints.values()} if dddl else set()
            )
            for name, line in sddl.other_constraints.items():
                if self._constraint_signature(line) not in target_other_sigs:
                    actions.append(
                        Action(
                            table=table,
                            kind="add_constraint",
                            sql=f"ALTER TABLE {q(table)} ADD {line}",
                            note="ограничение отсутствует",
                        )
                    )

        return actions

    def _backup(self, tables: Iterable[str]) -> str | None:
        tables = sorted(set(tables))
        if not tables:
            return None
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_db = f"{self.target_db}_backup_{stamp}"
        cur = self.dst.cursor()
        try:
            cur.execute(f"CREATE DATABASE {q(backup_db)}")
            for table in tables:
                cur.execute(
                    f"CREATE TABLE {q(backup_db)}.{q(table)} LIKE {q(self.target_db)}.{q(table)}"
                )
                cur.execute(
                    f"INSERT INTO {q(backup_db)}.{q(table)} SELECT * FROM {q(self.target_db)}.{q(table)}"
                )
            self.dst.commit()
            return backup_db
        finally:
            cur.close()

    def apply(
        self,
        actions: list[Action],
        *,
        allow_unsafe: bool = False,
        make_backup: bool = True,
    ) -> str | None:
        existing = set(self._list_tables(self.dst, self.target_db))
        affected_existing = [
            a.table for a in actions if a.table in existing and (a.safe or allow_unsafe)
        ]
        backup_db = self._backup(affected_existing) if make_backup else None

        cur = self.dst.cursor()
        try:
            for action in actions:
                if not action.safe and not allow_unsafe:
                    print(f"SKIP UNSAFE [{action.kind}] {action.table}: {action.note}")
                    continue
                print(f"APPLY [{action.kind}] {action.table}: {action.sql}")
                try:
                    cur.execute(action.sql)
                    self.dst.commit()
                except Exception:
                    self.dst.rollback()
                    raise
        finally:
            cur.close()
        return backup_db


def print_plan(actions: list[Action], warnings: list[str]) -> None:
    if not actions:
        print("Изменения не требуются.")
    for i, a in enumerate(actions, 1):
        flag = "SAFE" if a.safe else "UNSAFE"
        print(f"\n{i}. [{flag}] {a.kind} / {a.table}")
        if a.note:
            print(f"   Причина: {a.note}")
        print(f"   SQL: {a.sql}")
    if warnings:
        print("\nПредупреждения:")
        for w in warnings:
            print(f"- {w}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Безопасная синхронизация структуры MySQL БД по эталонной БД"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3306)
    parser.add_argument("--user", required=True)
    parser.add_argument("--password")
    parser.add_argument("--source-db", required=True)
    parser.add_argument("--target-db", required=True)
    parser.add_argument("--apply", action="store_true", help="применить план; без флага только dry-run")
    parser.add_argument(
        "--allow-unsafe",
        action="store_true",
        help="разрешить потенциально опасные ALTER (не рекомендуется)",
    )
    parser.add_argument("--no-backup", action="store_true", help="не создавать резервную БД")
    args = parser.parse_args()

    password = args.password if args.password is not None else getpass.getpass("MySQL password: ")
    config = {
        "host": args.host,
        "port": args.port,
        "user": args.user,
        "password": password,
        "autocommit": False,
    }

    sync = SchemaSynchronizer(config, config, args.source_db, args.target_db)
    try:
        plan = sync.build_plan()
        print_plan(plan, sync.warnings)
        if args.apply:
            backup = sync.apply(
                plan,
                allow_unsafe=args.allow_unsafe,
                make_backup=not args.no_backup,
            )
            if backup:
                print(f"\nГотово. Резервная копия: {backup}")
            else:
                print("\nГотово.")
        else:
            print("\nЭто dry-run. Для применения добавьте --apply.")
    finally:
        sync.close()


if __name__ == "__main__":
    main()
