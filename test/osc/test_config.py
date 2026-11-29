import pytest
from pydantic import ValidationError

from recs.osc.config import Command, Node


@pytest.mark.parametrize(
    'name', ['', 'x/y', 'x:y', 'x*', 'x?', 'CON', 'node.', 'node ']
)
def test_node_rejects_names_unsafe_for_portable_files(name: str) -> None:
    with pytest.raises(ValidationError, match='portable filename'):
        Node(name=name)


def test_node_accepts_portable_filename() -> None:
    assert Node(name='mixer-1').name == 'mixer-1'


def test_node_requires_a_complete_destination() -> None:
    with pytest.raises(ValidationError, match='supplied together'):
        Node(name='mixer', host='localhost')


@pytest.mark.parametrize('value', [2**31, -(2**31) - 1, 1e40, 'bad\0string'])
def test_command_rejects_arguments_that_cannot_be_encoded(
    value: int | float | str,
) -> None:
    with pytest.raises(ValidationError, match='OSC'):
        Command(path='/mixer', args=[value])
